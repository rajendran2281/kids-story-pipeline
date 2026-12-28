#!/usr/bin/env python3
"""Offline end-to-end test of the full weekly cycle (Mon write -> Sat judge ->
Sun produce) with a simulated LLM and placeholder images. No network, no GPU.

Run:  python tests/test_offline.py
"""
import datetime as dt
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import config as config_mod
from pipeline import judge as judge_mod
from pipeline import producer as producer_mod
from pipeline import storage
from pipeline import bundler, writer
from pipeline import qa
from pipeline.llm import LLM


class FakeLLM(LLM):
    """Simulates Ollama: outline -> chapters -> scores -> art plan."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = 0
        self.n = 0  # global paragraph counter: keeps fake prose non-repetitive

    def chat(self, system, user, temperature=None, json_mode=False):
        self.calls += 1
        if "failed these quality gates" in user:
            # title gate rejected the (reused) fake title: return a unique one
            self.title_fixes = getattr(self, "title_fixes", 0) + 1
            return f"The Lights of Karthik Street {self.title_fixes}"
        if "Create an ORIGINAL contemporary story outline" in user:
            return json.dumps({
                "title": "The Lights of Karthik Street",
                "protagonist": {"name": "Maya", "age": 11,
                                "appearance": "brown skin, curly black hair, red hoodie",
                                "personality": "curious, stubborn",
                                "want": "to win the school science fair"},
                "theme": "courage", "contemporary_hook": "community solar panels",
                "one_line_pitch": "Maya fights to light up her street.",
                "chapters": [{"number": i, "title": f"Chapter {i}",
                              "summary": "the plot moves forward",
                              "ending_beat": "and then..."} for i in range(1, 7)]})
        if "Write ONLY the text of this chapter" in user:
            paras = []
            for _ in range(60):
                self.n += 1
                n = self.n
                if n % 3 == 0:      # short punch
                    paras.append(f'"Panel {n} is dead," Maya said.')
                elif n % 3 == 1:    # medium
                    paras.append(f'Arjun checked wire {n} on roof section {n} of the old building.')
                else:               # long rolling sentence
                    paras.append(f'Maya watched panel {n} flicker in spot {n} '
                                  f'while Arjun climbed wire {n} toward corner '
                                  f'{n} of the roof.')
            return "\n\n".join(paras)  # unique, varied rhythm, third dialogue
        if "Score this story" in user:
            return json.dumps({
                "scores": {k: 8 for k in judge_mod.CRITERIA}, "total": 80,
                "one_line_verdict": "solid story"})
        if "Pick the single winner" in user:
            return json.dumps({"winner_date": "2026-12-21",
                               "winner_title": "The Lights of Karthik Street",
                               "justification": "Best emotional arc of the week.",
                               "polish_notes": ["check the ending pace",
                                                "illustrate the rooftop scene"]})
        if "Proofread this story" in user:
            return user.split("STORY:\n", 1)[1]
        if "Rewrite the story to lift every weak criterion" in user:
            return user.split("STORY DRAFT:\n", 1)[1].rsplit("\n\nRewrite", 1)[0]
        if "character_sheet" in user:
            return json.dumps({
                "character_sheet": "an 11-year-old girl, brown skin, curly black hair, "
                                   "signature red hoodie and blue jeans",
                "scenes": [{"id": "cover", "description": "Maya on a rooftop at sunset "
                                                          "over her street"}] +
                         [{"id": f"illus-{i}",
                           "description": f"scene {i} from the story"} for i in range(1, 6)]})
        raise AssertionError("unexpected prompt: " + user[:80])


def test_quality_gates(tmp: Path) -> None:
    """The no-low-quality guarantee: bad content must be caught and blocked."""
    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                    "IMAGES_ENABLED": "false"}):
        cfg = config_mod.load_config()
        for k in ("stories", "winners", "books"):
            cfg["paths"][k] = tmp / k
        config_mod.ensure_dirs(cfg)

        # 1) deterministic checks catch cliches, no-dialogue and filler
        bad = ("Little did he know, in the blink of an eye everything changed. " * 4
               + "The room was quiet. " * 100)
        failed = [c["check"] for c in qa.deterministic_checks(bad, cfg)
                  if not c["pass"]]
        assert "cliche scan" in failed and "dialogue share" in failed, failed

        # 2) banned words are caught before anything can ship
        bad2 = '"Damn it," he said. ' + "word " * 2500
        failed2 = [c["check"] for c in qa.deterministic_checks(bad2, cfg)
                   if not c["pass"]]
        assert "age safety" in failed2 and "dialogue share" not in failed2, failed2

        # 3) the publication bar: a week of below-bar stories publishes nothing
        class LowJudge(FakeLLM):
            def chat(self, system, user, temperature=None, json_mode=False):
                if "Score this story" in user:
                    import json
                    return json.dumps({"scores": {k: 6 for k in judge_mod.CRITERIA},
                                       "total": 60, "one_line_verdict": "meh"})
                return super().chat(system, user, temperature, json_mode)

        (tmp / "stories").mkdir(exist_ok=True)
        for d in (21, 22):
            (tmp / "stories" / f"story-2026-12-{d}.md").write_text(
                f"Title: Weak {d}\nDate: 2026-12-{d}\nReading age: 9-12\n"
                "Publishable: yes\n\n---\n\n"
                + '"Hi," Maya said.\n\nThey worked all night. ' * 400, encoding="utf-8")
        j = judge_mod.judge_week(LowJudge(cfg), cfg, dt.date(2026, 12, 26))
        assert "skipped" in j and "publication bar" in j["skipped"], j

        # 4) reader-psychology gates: moralizing and unreadable sentences block
        preachy = ("The moral of the story is that honesty matters, and she "
                   "learned an important lesson about being kind. " * 3
                   + '"Hi," Maya said.\n\nThey worked all night quietly. ' * 250)
        failed3 = [c["check"] for c in qa.deterministic_checks(preachy, cfg)
                  if not c["pass"]]
        assert any("moralizing" in f for f in failed3), failed3
        runon = "It was " + ("a very extremely quite unusually remarkably " * 12) + ". "
        runon += '"Hi," Maya said.\n\nThey worked all night quietly. ' * 300
        failed4 = [c["check"] for c in qa.deterministic_checks(runon, cfg)
                  if not c["pass"]]
        assert any("sentence rhythm" in f for f in failed4), failed4
        # 5) blind-AI style text gets quarantined
        robotic = ("Maya walked slowly to the big old house. " +
                   "She suddenly felt very nervous and quite unsure. "
                   "Her eyes widened and she couldn't help but smile. " * 3) * 30
        failed5 = [c["check"] for c in qa.deterministic_checks(robotic, cfg)
                  if not c["pass"]]
        assert any("AI tells" in f for f in failed5), failed5
        assert any("burstiness" in f for f in failed5), failed5
        assert any("filler economy" in f for f in failed5), failed5

        # 6) title gates: generic, sloppy, moralizing and franchise titles blocked
        bad_titles = ["The Big Adventure", "Courage",
                      "what i learned this summer", "MY NEW LIFE!!!",
                      "Harry Potter and the School"]
        for bt in bad_titles:
            tg = [c["check"] for c in qa.title_gates(bt, cfg) if not c["pass"]]
            assert tg, f"bad title passed the gates: {bt}"
        good = all(c["pass"] for c in qa.title_gates("The Riddle of Rusty Island", cfg))
        assert good, "a specific, attractive title should pass"
        print("quality gates: cliches/banned/low-bar/moralizing/runons/"
              "AI-style/generic-titles all BLOCKED")


def test_agent_o(tmp: Path) -> None:
    """Agent O's ops office: incident log, diagnosis rulebook, morning meeting
    with self-healing decisions, and the once-only restart rule."""
    from pipeline import status as st

    sd = tmp / "status"
    sd.mkdir(parents=True, exist_ok=True)

    # 1) the incident log: scrubbed, one line per failure, window respected
    rec = st.log_incident("W", "Daily Story Writer",
                          "editor revision call timed out\n  after 3600s",
                          "https://github.com/x/y/actions/runs/111",
                          status_dir=sd)
    assert rec["reason"] == "editor revision call timed out after 3600s", rec
    assert len(rec["reason"]) <= 300
    today = "2026-12-28"

    def _inc(date, agent, wf, reason, rid):
        return {"ts": "2026-12-28T10:00:00+00:00", "date_ist": date,
                "agent": agent, "workflow": wf, "reason": reason,
                "run_url": f"https://github.com/x/y/actions/runs/{rid}"}

    lines = [
        _inc(today, "W", "Daily Story Writer",
             "editor revision call timed out after 3600s", 111),
        _inc(today, "P", "KDP Book Producer",
             "runner received shutdown signal mid-job", 555),
        _inc(today, "P", "KDP Book Producer",
             "decrypt failed: wrong STORY_KEY", 222),
        _inc("2026-12-27", "J", "Weekly Story Judge",
             "ollama pull failed: connection refused", 444),
        _inc("2026-12-26", "J", "Weekly Story Judge",
             "ollama api/tags connection reset", 445),
        _inc("2026-12-10", "W", "Daily Story Writer",
             "ancient incident outside the 7-day window", 999),
    ]
    (sd / "incidents.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    week = st.load_incidents(days=7, status_dir=sd)
    assert len(week) == 5, f"window must drop the 18-day-old incident: {len(week)}"

    # 2) the diagnosis rulebook
    assert st.classify("call timed out after 3600s")["recovery"] == "RERUN"
    assert "Ollama" in st.classify("ollama pull failed: connection refused")["cause"]
    assert st.classify("decrypt failed: wrong STORY_KEY")["recovery"] == "HUMAN"
    assert st.classify("story gate score below minimum")["recovery"] == "DESIGNED"
    assert st.classify("something brand new exploded")["recovery"] == "RERUN"

    # 3) the morning meeting: attendance, restarts, escalation, prevention
    runs = [
        {"databaseId": 111, "workflowName": "Daily Story Writer",
         "conclusion": "failure", "createdAt": "2026-12-28T04:30:00Z"},
        {"databaseId": 333, "workflowName": "Daily Story Writer",
         "conclusion": "success", "createdAt": "2026-12-28T12:43:00Z"},
        {"databaseId": 555, "workflowName": "KDP Book Producer",
         "conclusion": "failure", "createdAt": "2026-12-28T09:00:00Z"},
        {"databaseId": 222, "workflowName": "KDP Book Producer",
         "conclusion": "failure", "createdAt": "2026-12-28T14:13:00Z"},
        {"databaseId": 444, "workflowName": "Weekly Story Judge",
         "conclusion": "failure", "createdAt": "2026-12-27T04:30:00Z"},
    ]
    rp = tmp / "runs.json"
    rp.write_text(json.dumps(runs), encoding="utf-8")
    monday = dt.date(2026, 12, 28)
    md, reruns = st.render_meeting(rp, status_dir=sd, today=monday)
    # writer self-recovered later -> not restarted; producer transient -> restarted
    assert reruns == ["555"], f"only run 555 should be restarted: {reruns}"
    assert "Writer (W): OK" in md and "Producer (P): FAILED" in md, md
    assert "RESTARTING failed run 555" in md, md
    assert "later run succeeded on its own" in md, md
    # human escalation for the encryption failure, prevention for the judge
    assert "STORY_KEY" in md and "HUMAN" in md, md
    assert "RECURRING (2x in 7 days): Judge" in md, md
    assert "Title:" not in md, "the meeting report must stay title-free"

    # 4) once-only restarts: the bookkeeping blocks a second restart of 555
    md2, reruns2 = st.render_meeting(rp, status_dir=sd, today=monday)
    assert reruns2 == [], "a run must never be restarted twice"
    assert "failed AGAIN after Agent O's earlier restart" in md2, md2
    print("agent O: incident log + rulebook + morning meeting + once-only restart OK")


def main() -> int:
    gates_tmp = Path(tempfile.mkdtemp(prefix="pipeline-gates-"))
    test_quality_gates(gates_tmp)
    shutil.rmtree(gates_tmp, ignore_errors=True)
    agent_o_tmp = Path(tempfile.mkdtemp(prefix="pipeline-agent-o-"))
    test_agent_o(agent_o_tmp)
    shutil.rmtree(agent_o_tmp, ignore_errors=True)
    tmp = Path(tempfile.mkdtemp(prefix="pipeline-e2e-"))
    print(f"workspace: {tmp}")
    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                    "IMAGES_ENABLED": "false",
                                    "STORY_KEY": "unit-test-key"}):
        cfg = config_mod.load_config()
        cfg["paths"]["stories"] = tmp / "stories"
        cfg["paths"]["winners"] = tmp / "winners"
        cfg["paths"]["books"] = tmp / "books"
        config_mod.ensure_dirs(cfg)
        llm = FakeLLM(cfg)

        # Monday: write
        w = writer.write_story(llm, None, cfg, dt.date(2026, 12, 21))
        assert "skipped" not in w, w
        print(f"write: {w['title']} ({w['words']} words) -> {w['file']}")
        assert w["words"] >= 2000, "word count gate failed"

        # 4 more weekdays
        for d in range(22, 26):
            ww = writer.write_story(llm, None, cfg, dt.date(2026, 12, d))
            assert "skipped" not in ww
        stories = list(cfg["paths"]["stories"].glob("story-*.md"))
        assert len(stories) == 5, f"expected 5 stories, got {len(stories)}"
        # Encryption at rest: files on disk carry the header and no plaintext
        raw = stories[0].read_text(encoding="utf-8")
        assert raw.startswith("-----PIPELINE-ENCRYPTED-v1-----"), \
            "story archive must be encrypted at rest when STORY_KEY is set"
        assert "Maya" not in raw and "Karthik" not in raw, \
            "plaintext leaked into the encrypted archive"
        # ... and the pipeline still reads them transparently (judge below)

        # Saturday: judge
        j = judge_mod.judge_week(llm, cfg, dt.date(2026, 12, 26))
        assert "skipped" not in j, j
        print(f"judge: winner {j['winner']} ({j['total']}/100) -> {j['record']}")
        # winner record is encrypted at rest (judge notes could leak plot
        # details); read it back through the decrypting reader
        wfile = cfg["paths"]["winners"] / j["record"]
        raw_record = wfile.read_text(encoding="utf-8")
        if raw_record.startswith("-----PIPELINE-ENCRYPTED-v1-----"):
            assert "story-2026-12-21" not in raw_record, \
                "winner record must be encrypted at rest"
            record = storage.load_winner_text(wfile)
        else:
            record = raw_record
        assert "story-2026-12-21" in record

        # Sunday: produce
        p = producer_mod.produce_book(llm, cfg, dt.date(2026, 12, 27))
        assert "skipped" not in p, p
        print(f"produce: {p['book_dir']}")
        print(f"  epub={p['epub']} cover={p['cover']} images={len(p['images'])}")
        assert p["compliance_pass"], p["checks"]

        import zipfile
        with zipfile.ZipFile(p["epub"]) as z:
            names = z.namelist()
            assert names[0] == "mimetype" and "OEBPS/nav.xhtml" in names
            assert any(n.endswith("cover-kdp.png") for n in names), "cover not embedded"
            # EPUB 3 conformance: required metadata, valid UUID, cover-first spine
            opf = z.read("OEBPS/content.opf").decode()
            assert 'property="dcterms:modified"' in opf, "dcterms:modified missing"
            import re as _re
            assert _re.search(r"urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-", opf), "invalid UUID"
            spine_at = opf.find("<spine>")
            assert opf.find('idref="coverpage"', spine_at) < \
                   opf.find('idref="titlepage"', spine_at), "book must open on the cover"
            assert "All rights reserved" in z.read("OEBPS/copyright.xhtml").decode()
        print("checks:", ", ".join(c["check"] for c in p["checks"] if c["pass"]))

        # Sunday night: Agent O reviews the final book before the CEO does
        r = producer_mod.review_book(llm, cfg, dt.date(2026, 12, 27))
        assert "skipped" not in r, r
        print(f"review: {r['verdict']} ({r['total']}/100) -> {r['book_dir']}")
        vfile = None
        for cand in cfg["paths"]["books"].glob("book-*/REVIEW-VERDICT.md"):
            vfile = cand
        assert vfile is not None, "review verdict not written"
        vtext = vfile.read_text(encoding="utf-8")
        assert "**PASS**" in vtext, vtext
        # verdict file must never leak the book title (public repo)
        assert "Karthik" not in vtext, "title leaked into the review verdict"
        # a second review run must skip (idempotent)
        r2 = producer_mod.review_book(llm, cfg, dt.date(2026, 12, 27))
        assert "skipped" in r2, r2
        print("review: re-run skips idempotently")
    # Monthly bundle: extra winner records for December, then bundle on Jan 1.
    # STORY_KEY must stay set here: the bundler decrypts the story archive.
    with patch.dict("os.environ", {"STORY_KEY": "unit-test-key",
                                   "PIPELINE_DATA_DIR": str(tmp)}):
        for wk, d in (("W51", 24), ("W50", 23)):
            (cfg["paths"]["winners"] / f"winner-2026-{wk}.md").write_text(
                f"Winner: story-2026-12-{d}\n\nWinner: story-2026-12-{d}",
                encoding="utf-8")
        b = bundler.bundle_month(cfg, dt.date(2027, 1, 1))
        assert "skipped" not in b, b
        print(f"bundle: {Path(b['book_dir']).name} "
              f"({len(b['stories'])} stories, {b['words']:,} words) -> {Path(b['epub']).name}")
        assert b["compliance_pass"], b["checks"]
        import zipfile as _zf
        with _zf.ZipFile(b["epub"]) as z:
            names = z.namelist()
            assert names[0] == "mimetype"
            assert "OEBPS/story1.xhtml" in names and "OEBPS/story2.xhtml" in names

        # Backup export: decrypts the encrypted archive to plaintext files
        import run_agent as _ra
        out_dir = tmp / "backup"
        assert _ra.cmd_export(cfg, str(out_dir)) == 0
        exported = (out_dir / "story-2026-12-21.md").read_text(encoding="utf-8")
        assert "Maya" in exported, "exported backup must be readable plaintext"
        print("export: encrypted archive decrypted to plaintext backup OK")

    print("\nE2E OK — full weekly cycle + monthly bundle work offline")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
