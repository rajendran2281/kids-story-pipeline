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
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import config as config_mod
from pipeline import judge as judge_mod
from pipeline import producer as producer_mod
from pipeline import storage
from pipeline import bundler, writer
from pipeline import status
from pipeline import qa
from pipeline.llm import LLM


class FakeLLM(LLM):
    """Simulates Ollama: outline -> chapters -> scores -> art plan."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = 0
        self.n = 0  # global paragraph counter: keeps fake prose non-repetitive
        self.user_prompts = []  # v1.33: lets tests verify prompt injection

    def chat(self, system, user, temperature=None, json_mode=False):
        self.calls += 1
        self.user_prompts.append(user)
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
        if "sentence surgery" in user:
            # rewrite every flagged sentence without any stock phrasing
            out = {"rewrites": []}
            for line in user.splitlines():
                if line.strip() and line.strip()[0].isdigit() and ":" in line:
                    _id, sent = line.split(":", 1)
                    out["rewrites"].append({
                        "id": int(_id.strip()),
                        "text": "Maya gripped the rail and looked away."})
            return json.dumps(out)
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


def test_surgical_revision(tmp: Path) -> None:
    """v1.39 sentence surgery: stock phrases are repaired in ONE small LLM
    call (a few sentences), not via a 60-minute full-story rewrite."""
    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                   "IMAGES_ENABLED": "false"}):
        cfg = config_mod.load_config()
        good = " ".join(f"Maya counted wire {i} on roof section {i}. "
                        for i in range(1, 15))
        bad = ("Her eyes sparkled with excitement. Maya counted the panels twice. "
               "Her heart pounded. Arjun waved from the roof. "
               "She couldn't help but grin. Her heart raced. "
               "Maya gripped the ladder and climbed.")
        flagged = qa.flagged_sentences(bad, cfg)
        assert len(flagged) == 4, flagged
        assert all("sparkled" in s or "pounded" in s or "couldn't" in s
                   or "raced" in s for _, s in flagged), flagged
        seen = []
        class StubLLM:
            def json_chat(self, system, user, temperature=None):
                seen.append(user)
                ids = [int(l.split(":", 1)[0]) for l in user.splitlines()
                       if l.strip() and l.strip()[0].isdigit()]
                return {"rewrites": [
                    {"id": i, "text": "Maya gripped the railing and stared."}
                    for i in ids]}
        fixed_text, fixed = qa.surgical_revision(StubLLM(), cfg, bad)
        assert fixed == len(flagged), (fixed, len(flagged))
        assert qa.tell_matches(fixed_text) == [] or \
            len(qa.tell_matches(fixed_text)) < len(qa.tell_matches(bad))
        assert "eyes sparkled" not in fixed_text.lower()
        assert "heart pounded" not in fixed_text.lower()
        # the call payload stays SMALL: only the flagged sentences go out,
        # never the full story
        assert len(seen) == 1
        assert "Maya counted the panels twice" not in seen[0]
        assert "Arjun waved from the roof" not in seen[0]
        assert "Maya gripped the ladder" not in seen[0]
        assert "eyes sparkled" in seen[0], "flagged sentence must be sent"
        # clean prose gets no LLM call at all
        seen.clear()
        text2, fixed2 = qa.surgical_revision(StubLLM(), cfg, good)
        assert fixed2 == 0 and not seen, "clean text must not trigger surgery"
        print("quality: surgical revision repairs stock phrases in one "
              "small call OK")


def test_quality_loop(tmp: Path) -> None:
    """v1.33 quality loop: refused week -> scorecard numbers -> Agent O's
    post-mortem -> writer FOCUS.md -> the focus is injected into the next
    outline -> the morning meeting reports the whole thing."""
    from pipeline import postmortem as pm_mod
    from pipeline import quality as quality_mod

    class LowJudge(FakeLLM):
        def chat(self, system, user, temperature=None, json_mode=False):
            if "Score this story" in user:
                import json
                return json.dumps({"scores": {k: 6 for k in judge_mod.CRITERIA},
                                   "total": 60, "one_line_verdict": "meh"})
            if "root-cause meeting" in system:
                return ("## Root cause\nDialogue and emotional resonance stayed "
                        "flat at 6/10 across every story and every criterion; "
                        "the week never approached the bar.\n\n"
                        "## Focus rules for next week\n"
                        "- Vary dialogue rhythm; let short lines carry emotion.\n"
                        "- Give every scene one concrete sensory detail.\n"
                        "- Chapter titles stay vivid and specific.\n")
            return super().chat(system, user, temperature, json_mode)

    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                   "IMAGES_ENABLED": "false",
                                   "STORY_KEY": "unit-test-key"}):
        cfg = config_mod.load_config()
        for k in ("stories", "winners", "books"):
            cfg["paths"][k] = tmp / k
        config_mod.ensure_dirs(cfg)
        llm = LowJudge(cfg)

        # 1) a refused week saves a NUMBERS-ONLY scorecard (title-free)
        (tmp / "stories").mkdir(exist_ok=True)
        for d in (21, 22):
            (tmp / "stories" / f"story-2026-12-{d}.md").write_text(
                f"Title: Weak {d}\nDate: 2026-12-{d}\nReading age: 9-12\n"
                "Publishable: yes\n\n---\n\n"
                + '"Hi," Maya said.\n\nThey worked all night. ' * 400,
                encoding="utf-8")
        j = judge_mod.judge_week(llm, cfg, dt.date(2026, 12, 26))
        assert "skipped" in j and "publication bar" in j["skipped"], j
        card = quality_mod.latest_scorecard()
        assert card and card["week"] == "2026-W52" and card["winner"] is None, card
        raw = (tmp / "quality" / "week-2026-W52.json").read_text(encoding="utf-8")
        assert "Weak 21" not in raw and "title" not in raw.lower(), \
            "the scorecard must be numbers + story IDs only"

        # 2) Agent O's post-mortem: analysis + focus rules for the writer
        pm = pm_mod.run_postmortem(llm)
        assert pm.get("week") == "2026-W52", pm
        focus = quality_mod.focus_text()
        assert "sensory detail" in focus, focus
        assert "title" not in focus.lower(), \
            "the scrub must keep story-title lines away from the writer focus"
        pm_md = (tmp / "quality" / "postmortem-2026-W52.md").read_text(encoding="utf-8")
        assert "Root cause" in pm_md and "6/10" in pm_md
        pm2 = pm_mod.run_postmortem(llm)
        assert pm2.get("skipped"), "post-mortem must be idempotent per week"

        # 3) the writer applies the focus in its next outline prompt
        w = writer.write_story(llm, None, cfg, dt.date(2026, 12, 28))
        assert "skipped" not in w, w
        outline_prompt = next(p for p in llm.user_prompts
                               if "Create an ORIGINAL contemporary story outline" in p)
        assert "EDITORIAL FOCUS" in outline_prompt, "focus was not injected"
        assert "sensory detail" in outline_prompt

        # 4) the morning meeting's quality watch reports the refused week
        rp = tmp / "runs.json"
        rp.write_text("[]", encoding="utf-8")
        md, _ = status.render_meeting(rp, status_dir=tmp / "status",
                                      today=dt.date(2026, 12, 27))
        assert "Quality watch" in md and "REFUSED" in md, md
        assert "weak criteria" in md and "post-mortem done" in md, md
        print("quality loop: refused week -> scorecard -> post-mortem -> "
              "writer focus -> meeting report OK")


def test_weekly_review(tmp: Path) -> None:
    """v1.41 Agent O orchestrator: a WINNING week still gets a meeting -
    the ops review discusses the week's incidents, retries and call
    outcomes, curates the writer's FOCUS rules, records recommended
    actions for the owner, and appends a title-free summary to
    orchestrator-log.jsonl. Dispatch: winner -> review, refused ->
    post-mortem. No network."""
    from pipeline import postmortem as pm_mod
    from pipeline import quality as quality_mod
    from pipeline.status import today_ist

    class Reviewer(FakeLLM):
        def chat(self, system, user, temperature=None, json_mode=False):
            if "chose a winner" in user:            # the v1.41 ops review
                self.user_prompts.append(user)
                return json.dumps({
                    "review": "One writer revision timed out and was "
                              "retried automatically; the week still "
                              "produced five publishable stories and the "
                              "call queue issue is a free-tier capacity "
                              "problem, already auto-retried. Dialogue "
                              "stayed the strongest criterion; keep the "
                              "sensory-detail push. Meeting closed: a "
                              "solid week, ship the book.",
                    "focus_rules": [
                        "Keep dialogue rhythm varied; short lines carry emotion.",
                        "Give every scene one concrete sensory detail.",
                        "Open chapters mid-action, never with weather.",
                        "End each chapter on a question or a turn."],
                    "actions": [
                        "raise the daily-writer timeout only if the retry "
                        "log shows more timeouts next week"]})
            if "root-cause meeting" in system:     # the v1.33 post-mortem
                return ("## Root cause\nAll criteria stayed flat.\n\n"
                        "## Focus rules for next week\n"
                        "- Vary dialogue rhythm.\n")
            return super().chat(system, user, temperature, json_mode)

    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                   "IMAGES_ENABLED": "false",
                                   "STORY_KEY": "unit-test-key"}):
        cfg = config_mod.load_config()
        config_mod.ensure_dirs(cfg)
        llm = Reviewer(cfg)

        # 1) a winning week's scorecard (numbers + story IDs only)
        (tmp / "quality").mkdir(exist_ok=True)
        (tmp / "quality" / "week-2026-W53.json").write_text(json.dumps({
            "week": "2026-W53", "winner": "story-2027-01-01", "gate": 72,
            "scored": 5, "quarantined": 0,
            "stories": [{"date": "2027-01-01", "total": 84, "scores": {}},
                        {"date": "2026-12-29", "total": 77, "scores": {}}]}),
            encoding="utf-8")

        # 2) the week's operational record: one incident, one failed call
        today = today_ist()
        status_dir = tmp / "status"
        status_dir.mkdir(exist_ok=True)
        (status_dir / "incidents.jsonl").write_text(json.dumps({
            "ts": "2027-01-01T10:00:00+00:00",
            "date_ist": today.isoformat(),
            "agent": "W", "workflow": "Daily Writer",
            "reason": "editor revision call timed out after 3600s",
            "run_url": ""}) + "\n", encoding="utf-8")
        (status_dir / "call-log.jsonl").write_text(json.dumps({
            "ts": "2027-01-01T20:00:00+00:00", "week": None,
            "date_ist": today.isoformat(), "outcome": "no-card",
            "ok": False, "chars": 143, "verdict": None,
            "transport": "telegram",
            "detail": "call queued by CallMeBot (line busy)"}) + "\n",
            encoding="utf-8")

        # 3) dispatch: winner week -> the ops review, not the post-mortem
        res = pm_mod.run(llm)
        assert res.get("mode") == "review" and res["week"] == "2026-W53", res
        assert res["incidents"] == 1 and res["best"] == 84, res
        assert res["actions"], "the owner must get recommended actions"

        # the meeting saw the incident and the failed call
        review_prompt = next(p for p in llm.user_prompts if "chose a winner" in p)
        assert "timed out after 3600s" in review_prompt, \
            "the incident reason must reach Agent O"
        assert "queued by CallMeBot" in review_prompt, \
            "the failed call outcome must reach Agent O"
        assert "EDITORIAL FOCUS" not in review_prompt  # focus block, not writer prompt

        # 4) the review file: committed, title-free, with focus + actions
        rev_md = (tmp / "quality" / "review-2026-W53.md").read_text(
            encoding="utf-8")
        assert "Weekly Review" in rev_md and "1 incident(s)" in rev_md, rev_md
        assert "Focus rules for next week" in rev_md, rev_md
        assert "Recommended actions for the owner" in rev_md, rev_md
        assert "title" not in rev_md.lower(), "the review must stay title-free"

        # 5) FOCUS.md refreshed (max 6 rules) + orchestrator log appended
        focus = quality_mod.focus_text()
        assert "sensory detail" in focus, focus
        assert len([ln for ln in focus.splitlines()
                    if ln.startswith("- ")]) <= 6, focus
        olog = (status_dir / "orchestrator-log.jsonl").read_text(
            encoding="utf-8")
        rec = json.loads(olog.strip().splitlines()[-1])
        assert rec["week"] == "2026-W53" and rec["mode"] == "review", rec
        assert rec["incidents"] == 1 and rec["focus_rules"] == 4, rec
        assert "title" not in olog.lower(), "the orchestrator log stays title-free"

        # 6) idempotent per week
        res2 = pm_mod.run(llm)
        assert res2.get("skipped") and "already reviewed" in res2["skipped"], res2

        # 7) dispatch back: a refused week still gets the post-mortem
        (tmp / "quality" / "week-2026-W54.json").write_text(json.dumps({
            "week": "2026-W54", "winner": None, "gate": 72,
            "scored": 2, "quarantined": 0,
            "stories": [{"date": "2027-01-05", "total": 61, "scores": {}}]}),
            encoding="utf-8")
        res3 = pm_mod.run(llm)
        assert res3.get("week") == "2026-W54" and "mode" not in res3, res3
        assert (tmp / "quality" / "postmortem-2026-W54.md").exists()
        print("orchestrator: winning week -> ops review (incidents + call "
              "outcomes discussed, focus curated, actions recorded) OK")


def test_weekly_call(tmp: Path) -> None:
    """v1.37 Sunday call: scorecard + book + verdict -> a compact Tamil
    briefing (<=250 chars, free Telegram call cap) -> the CallMeBot
    Telegram + GSM URLs -> a title-free call log -> the 36-hour
    idempotency window. No network: _http_get is patched."""
    from pipeline import weeklycall as wc

    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp),
                                   "IMAGES_ENABLED": "false",
                                   "STORY_KEY": ""}):
        cfg = config_mod.load_config()
        for k in ("stories", "winners", "books"):
            cfg["paths"][k] = tmp / k
        config_mod.ensure_dirs(cfg)

        # 1) the week's records: winner + built book + zero incidents
        (tmp / "quality").mkdir(exist_ok=True)
        (tmp / "quality" / "week-2026-W52.json").write_text(json.dumps({
            "week": "2026-W52", "winner": "story-2026-12-25", "gate": 72,
            "scored": 5, "quarantined": 0,
            "stories": [{"date": "2026-12-25", "total": 80, "scores": {}}]}),
            encoding="utf-8")
        (tmp / "stories" / "story-2026-12-25.md").write_text(
            "Title: The Robot Friend\nWords: 4200\nDate: 2026-12-25\n"
            "Reading age: 9-12\nPublishable: yes\n\n---\n\n"
            + '"Hi," Maya said. ' * 300, encoding="utf-8")
        (tmp / "winners" / "winner-2026-W52.md").write_text(
            "## Winner\n\n**Winner: story-2026-12-25**\n", encoding="utf-8")
        book = tmp / "books" / "book-2026-W52"
        book.mkdir(parents=True)
        (book / "COMPLIANCE.md").write_text(
            "## KDP compliance checklist\n\n| Check | Result | Detail |\n"
            "| --- | --- | --- |\n| min length | PASS | 4200 words |\n",
            encoding="utf-8")
        (tmp / "status").mkdir(exist_ok=True)
        (tmp / "status" / "incidents.jsonl").write_text("", encoding="utf-8")

        sunday = dt.date(2026, 12, 27)
        st = wc.week_status(cfg, sunday)
        assert st["outcome"] == "winner-book" and st["best"] == 80, st
        assert st["title"] == "The Robot Friend", st
        script = wc.build_script(st)
        assert "The Robot Friend" in script and "80" in script, script
        assert "அக்ஷரா பேசுறேன்" in script and "ரிப்போர்ட்" in script, \
            "the briefing must sound like a casual chat, not a formal read-out"
        assert len(script) <= wc.MAX_CHARS, len(script)

        # 2) the review verdict (Monday backstop case) reaches the briefing
        (book / "REVIEW-VERDICT.md").write_text(
            "Verdict: **PASS**", encoding="utf-8")
        st = wc.week_status(cfg, dt.date(2026, 12, 28))
        assert st["verdict"] == "PASS", st
        assert "ரிவியூவும் பாஸ்" in wc.build_script(st)

        # 3) send_call: Telegram (free, default) + GSM URLs carry the
        #    script + Tamil voice; the response body decides success
        #    (CallMeBot answers HTTP 200 even when it SKIPS the call)
        OK_BODY = ("Checking Authorization for @boss... Autorization OK "
                   "User: @boss Text to speech: <echo> Starting Telegram "
                   "Audio Call. Checking if line is busy... "
                   "Script started! End.")
        FLOOD_BODY = ("Checking Authorization for @boss... Autorization OK "
                      "Starting Telegram Audio Call. Error: FLOOD - Too "
                      "many users making calls at this time. "
                      "This call was skipped.")
        UNAUTH_BODY = ("Checking Authorization for @boss... Using bot: "
                       "@CallMeBot_API Authorization for user @boss is "
                       "not received. Warning! User not authorized.")
        # v1.40: a queued call may NEVER ring - it must not be reported
        # as success just because the body carries no FLOOD marker
        QUEUED_BODY = ("Checking Authorization for @boss... Autorization OK "
                       "Starting Telegram Audio Call. Checking if line is "
                       "busy... Line is busy (call queued).")
        SKIPPED_BODY = ("Checking Authorization for @boss... Autorization OK "
                        "Starting Telegram Audio Call. "
                        "This call was skipped.")
        seen = []
        bodies = [OK_BODY, OK_BODY, FLOOD_BODY, UNAUTH_BODY,
                  QUEUED_BODY, SKIPPED_BODY]
        def fake_get(url, timeout=30):
            seen.append(url)
            return 200, bodies.pop(0)
        orig_get = wc._http_get
        wc._http_get = fake_get
        try:
            # telegram WITHOUT apikey (not needed for Telegram calls)
            rs = wc.send_call(script, transport="telegram", user="@boss",
                              voice="ta-IN-Standard-A")
            # gsm fallback (apikey still required there)
            rs += wc.send_call(script, transport="gsm",
                               phone="+919999999999", apikey="key123",
                               voice="ta-IN-Standard-A")
            # a flooded call must be reported as FAILED so the Monday
            # backstop retries (the 36h window keys on success only)
            rs += wc.send_call(script, transport="telegram", user="@boss",
                              voice="ta-IN-Standard-A")
            # an unauthorized user must be reported as FAILED too
            rs += wc.send_call(script, transport="telegram", user="@boss",
                              voice="ta-IN-Standard-A")
            # v1.40: a queued call (line busy) is NOT a placed call...
            rs += wc.send_call(script, transport="telegram", user="@boss",
                              voice="ta-IN-Standard-A")
            # ...and neither is a generic "call was skipped" answer
            rs += wc.send_call(script, transport="telegram", user="@boss",
                              voice="ta-IN-Standard-A")
            rs += wc.send_call(script)   # no creds -> graceful skip
        finally:
            wc._http_get = orig_get
        assert rs[0]["ok"] and "call placed" in rs[0]["detail"], rs[0]
        assert rs[1]["ok"] and "call placed" in rs[1]["detail"], rs[1]
        assert not rs[2]["ok"] and "flood" in rs[2]["detail"].lower(), rs[2]
        assert not rs[3]["ok"] and "not authorized" in rs[3]["detail"], rs[3]
        assert not rs[4]["ok"] and "queued" in rs[4]["detail"].lower(), rs[4]
        assert not rs[5]["ok"] and "skipped" in rs[5]["detail"].lower(), rs[5]
        assert rs[-1]["ok"] is False, "no-credentials must not raise"
        assert seen[0].startswith(wc.TELEGRAM_ENDPOINT), seen
        assert urllib.parse.quote_plus(script) in seen[0], "script not sent"
        assert "rpt=2" in seen[0], "the briefing must be spoken twice"
        assert "user=%40boss" in seen[0] and "apikey" not in seen[0], \
            "telegram needs only the username"
        assert seen[1].startswith(wc.CALL_ENDPOINT) \
            and "%2B919999999999" in seen[1] and "apikey=key123" in seen[1], seen

        # 3b) v1.40 in-run retries: FLOOD then queued then placed ->
        #     two 70s waits, three hits, final result OK
        waits = []
        bodies[:] = [FLOOD_BODY, QUEUED_BODY, OK_BODY]
        seen2 = len(seen)
        wc._http_get = fake_get
        try:
            rr = wc.send_call_retrying(script, transport="telegram",
                                       user="@boss", attempts=3, wait_s=5,
                                       sleeper=waits.append)
            assert rr[0]["ok"] and "call placed" in rr[0]["detail"], rr
            assert waits == [5, 5], "a busy answer must be retried"
            assert len(seen) - seen2 == 3, "three attempts must be made"
            # an authorization failure is NOT transient -> no retry
            bodies[:] = [UNAUTH_BODY]
            seen2 = len(seen)
            waits.clear()
            rr = wc.send_call_retrying(script, transport="telegram",
                                       user="@boss", attempts=3, wait_s=5,
                                       sleeper=waits.append)
            assert not rr[0]["ok"] and "not authorized" in rr[0]["detail"], rr
            assert waits == [] and len(seen) - seen2 == 1, \
                "non-transient failures must not be retried"
        finally:
            wc._http_get = orig_get

        # 4) the call log is TITLE-FREE and the 36h window blocks a re-call
        wc.log_call(st, True, len(script), transport="telegram+gsm",
                    detail="call accepted (call placed)")
        raw = (tmp / "status" / "call-log.jsonl").read_text(encoding="utf-8")
        assert "Robot Friend" not in raw, "the call log must stay title-free"
        assert '"outcome": "winner-book"' in raw
        assert '"transport": "telegram+gsm"' in raw
        assert '"detail": "call accepted (call placed)"' in raw, \
            "the title-free CallMeBot outcome must be diagnosable later"
        assert wc._last_call_age_hours() is not None
        assert wc._last_call_age_hours() < wc.SKIP_WINDOW_HOURS
        wc.log_call(st, False, len(script))
        assert wc._last_call_age_hours() < wc.SKIP_WINDOW_HOURS, \
            "the retry window must key on the last SUCCESSFUL call"

        # 5) a refused week: no title, the quality-loop message instead
        (tmp / "quality" / "week-2026-W53.json").write_text(json.dumps({
            "week": "2026-W53", "winner": None, "gate": 72,
            "scored": 5, "quarantined": 0,
            "stories": [{"date": "2027-01-01", "total": 60, "scores": {}}]}),
            encoding="utf-8")
        st2 = wc.week_status(cfg, dt.date(2027, 1, 3))
        assert st2["outcome"] == "refused" and st2["best"] == 60, st2
        s2 = wc.build_script(st2)
        assert "Robot Friend" not in s2 and "60" in s2, s2
        assert "அக்ஷரா பேசுறேன்" in s2 and "ஒரு கதையும்" in s2 \
            and "கவலை வேண்டாம்" in s2 and "பாத்துட்டேன்" in s2, \
            "the refusal must be explained as a casual chat"
        assert len(s2) <= wc.MAX_CHARS, len(s2)

        # 6) a long title is truncated so the script stays under the cap
        st["title"] = "T" * 60
        s3 = wc.build_script(st)
        assert len(s3) <= wc.MAX_CHARS, len(s3)
        print("weekly call: Telegram/GSM transports + compact Tamil "
              "briefings + title-free log + 36h window OK")


def test_voice_note(tmp: Path) -> None:
    """v1.42 guaranteed channel: the briefing is rendered to an MP3
    (Edge neural Tamil TTS - a fake synthesizer is injected) and
    delivered as a Telegram voice note via the owner's own bot (stdlib
    multipart, _http_post is patched). Missing credentials skip
    politely, a TTS or Telegram failure is reported title-free, and the
    note keeps its OWN 36h success window - separate from the ringing
    call's."""
    from pipeline import weeklycall as wc

    with patch.dict("os.environ", {"PIPELINE_DATA_DIR": str(tmp)}):
        # 1) happy path: TTS renders, Telegram accepts
        tts_calls = []
        def fake_tts(text, voice, out_path):
            tts_calls.append((text, voice))
            Path(out_path).write_bytes(b"ID3 fakemp3 " + text.encode("utf-8"))
        posts = []
        def fake_post(url, data, headers, timeout=90):
            posts.append((url, data, headers))
            return 200, json.dumps({"ok": True, "result": {"message_id": 7}})
        orig_post = wc._http_post
        wc._http_post = fake_post
        try:
            r = wc.send_voice_note("ஹலோ பாஸ், அக்ஷரா பேசுறேன்! ஸ்கோர் 80.",
                                   token="123:ABC", chat_id="555",
                                   voice="ta-IN-PallaviNeural",
                                   tts_fn=fake_tts, work_dir=str(tmp))
            assert r["ok"] and "delivered" in r["detail"], r
        finally:
            wc._http_post = orig_post
        assert len(tts_calls) == 1 \
            and tts_calls[0][1] == "ta-IN-PallaviNeural", tts_calls
        url, data, headers = posts[0]
        assert url == "https://api.telegram.org/bot123:ABC/sendVoice", url
        body = data.decode("utf-8", "replace")
        assert 'name="chat_id"' in body and "555" in body, \
            "the chat id must reach the Bot API"
        assert "ID3 fakemp3" in body, "the synthesized audio must be uploaded"
        assert "multipart/form-data" in headers["Content-Type"], headers
        assert not list(tmp.glob("akshara-note-*.mp3")), \
            "the temp audio file must be cleaned up"

        # 2) Telegram rejects (e.g. the user never pressed Start) ->
        #    failed with a title-free, diagnosable reason
        def fake_post_reject(url, data, headers, timeout=90):
            return 403, json.dumps({"ok": False,
                                    "description":
                                    "Forbidden: bot can't initiate conversation"})
        wc._http_post = fake_post_reject
        try:
            r = wc.send_voice_note("ஹலோ பாஸ்", token="123:ABC", chat_id="555",
                                   tts_fn=fake_tts, work_dir=str(tmp))
            assert not r["ok"] and "Forbidden" in r["detail"], r
        finally:
            wc._http_post = orig_post

        # 3) TTS produced no audio -> fail WITHOUT posting anything
        posts.clear()
        r = wc.send_voice_note("ஹலோ", token="123:ABC", chat_id="555",
                               tts_fn=lambda t, v, p: None, work_dir=str(tmp))
        assert not r["ok"] and "no audio" in r["detail"], r
        assert posts == [], "nothing must be posted when TTS fails"

        # 4) missing credentials -> polite skip, no TTS call, no post
        tts_calls.clear()
        r = wc.send_voice_note("ஹலோ", tts_fn=fake_tts, work_dir=str(tmp))
        assert not r["ok"] and "missing" in r["detail"], r
        assert tts_calls == [] and posts == []

        # 5) the note window is SEPARATE from the ringing call window
        st = {"week": "2026-W52", "outcome": "winner-book", "verdict": None}
        wc.log_call(st, True, 180, transport="voice-note",
                    detail="voice note delivered by the Telegram bot")
        assert wc._last_note_age_hours() is not None \
            and wc._last_note_age_hours() < wc.SKIP_WINDOW_HOURS
        assert wc._last_call_age_hours() is None, \
            "a delivered voice note must NOT count as a placed call"
        wc.log_call(st, True, 180, transport="telegram",
                    detail="call accepted (call placed)")
        assert wc._last_call_age_hours() is not None \
            and wc._last_call_age_hours() < wc.SKIP_WINDOW_HOURS
        assert wc._last_note_age_hours() is not None \
            and wc._last_note_age_hours() < wc.SKIP_WINDOW_HOURS
        raw = (tmp / "status" / "call-log.jsonl").read_text(encoding="utf-8")
        assert "ஹலோ" not in raw and "ID3" not in raw, \
            "the call log must stay title-free and audio-free"
        assert '"transport": "voice-note"' in raw

        # 6) v1.44 resilience: edge-tts crashes with the live-observed
        #    bare ValueError on the FIRST try and succeeds on the retry
        import types
        calls = {"n": 0}
        class _Comm:
            def __init__(self, text, voice):
                self._t, self._v = text, voice
            async def save(self, path):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ValueError(
                        "Expecting value: line 1 column 1 (char 0)")
                Path(path).write_bytes(b"ID3 edge ok")
        fake_edge = types.ModuleType("edge_tts")
        fake_edge.Communicate = _Comm
        mp3 = tmp / "tts-retry.mp3"
        sys.modules["edge_tts"] = fake_edge
        try:
            out = wc._tts_mp3("ஹலோ பாஸ்", "ta-IN-PallaviNeural", mp3)
            assert out == mp3 and mp3.read_bytes() == b"ID3 edge ok"
            assert calls["n"] == 2, "edge-tts must get exactly 2 tries"
        finally:
            del sys.modules["edge_tts"]

        # 7) edge-tts keeps failing -> the FREE gTTS Tamil fallback
        #    renders the note (fake gtts module; no network)
        class _CommBroken:
            def __init__(self, text, voice):
                pass
            async def save(self, path):
                raise ValueError("Expecting value: line 1 column 1 (char 0)")
        fake_edge2 = types.ModuleType("edge_tts")
        fake_edge2.Communicate = _CommBroken
        gtts_seen = {}
        class _gTTS:
            def __init__(self, text, lang):
                gtts_seen["text"], gtts_seen["lang"] = text, lang
            def save(self, path):
                Path(path).write_bytes(b"ID3 gtts ok")
        fake_gtts = types.ModuleType("gtts")
        fake_gtts.gTTS = _gTTS
        mp3b = tmp / "tts-fallback.mp3"
        sys.modules["edge_tts"] = fake_edge2
        sys.modules["gtts"] = fake_gtts
        try:
            out = wc._tts_mp3("ஹலோ பாஸ்", "ta-IN-PallaviNeural", mp3b)
            assert out == mp3b and mp3b.read_bytes() == b"ID3 gtts ok"
            assert gtts_seen["lang"] == "ta" \
                and gtts_seen["text"] == "ஹலோ பாஸ்", gtts_seen
        finally:
            del sys.modules["edge_tts"]
            del sys.modules["gtts"]

        # 8) every engine fails -> the failure detail now carries the
        #    SHORT SAFE reason (title-free) so breakage is diagnosable;
        #    nothing is posted to Telegram
        class _gTTSBroken:
            def __init__(self, text, lang):
                pass
            def save(self, path):
                raise OSError("gtts endpoint unreachable")
        fake_gtts_broken = types.ModuleType("gtts")
        fake_gtts_broken.gTTS = _gTTSBroken
        sys.modules["edge_tts"] = fake_edge2
        sys.modules["gtts"] = fake_gtts_broken
        posts.clear()
        try:
            r = wc.send_voice_note("ஹலோ பாஸ் ஸ்கோர் 80", token="123:ABC",
                                   chat_id="555", work_dir=str(tmp))
            assert not r["ok"], r
            assert "ValueError" in r["detail"] \
                and "Expecting value" in r["detail"], r
            assert "ஹலோ" not in r["detail"], "the reason must stay title-free"
            assert posts == [], "nothing must be posted when TTS fails"
        finally:
            del sys.modules["edge_tts"]
            del sys.modules["gtts"]
        raw = (tmp / "status" / "call-log.jsonl").read_text(encoding="utf-8")
        assert "ஹலோ" not in raw, "the call log must stay title-free"
        print("voice note: Edge neural TTS + retry + gTTS fallback + safe "
              "failure detail OK")


def test_own_ring(tmp: Path) -> None:
    """v1.43 own Telegram ring: Akshara's own account calls the owner
    directly (Telethon + NTgCalls). The real engine does network I/O, so
    the test injects a fake engine and a fake TTS; the module under test
    is the window logic, the credential guard, the engine wiring and the
    title-free call log. A successful own-ring must satisfy the shared
    "call" window so CallMeBot demotes to backup."""
    from pipeline import ownring as orng
    from pipeline import weeklycall as wc

    env = {"PIPELINE_DATA_DIR": str(tmp),
           "AKSHARA_SESSION": "session-string",
           "AKSHARA_API_ID": "12345",
           "AKSHARA_API_HASH": "abcdef",
           "AKSHARA_TARGET": "998877"}
    with patch.dict("os.environ", env):
        # 0) missing secrets -> polite skip, no engine call, no log
        with patch.dict("os.environ", {"AKSHARA_SESSION": "",
                                       "AKSHARA_API_ID": "",
                                       "AKSHARA_API_HASH": "",
                                       "AKSHARA_TARGET": ""}):
            assert orng.main() == 0, "missing credentials must skip politely"
            assert not (tmp / "status" / "call-log.jsonl").exists()

        engine_calls = []
        def fake_engine(mp3, target, api_id, api_hash, session):
            # the file must exist AT CALL TIME (main() cleans it afterwards)
            assert mp3.exists() and mp3.stat().st_size > 0, \
                "the engine must receive a synthesized audio file"
            engine_calls.append((mp3, target, api_id, api_hash, session))
            return {"ok": True,
                    "detail": "own ring delivered (answered, briefing played)"}
        orig_engine = orng._ring_engine
        orig_tts = orng._tts_engine
        def fake_tts(script, voice, out_path):
            Path(out_path).write_bytes(b"ID3 akshara-fake")
            return out_path
        orng._ring_engine = fake_engine
        orng._tts_engine = fake_tts
        try:
            # 1) happy path: ring placed, engine gets the synthesized MP3
            rc = orng.main()
            assert rc == 0, rc
            assert len(engine_calls) == 1, engine_calls
            mp3, target, api_id, api_hash, session = engine_calls[0]
            assert (target, api_id, api_hash, session) == \
                (998877, 12345, "abcdef", "session-string"), engine_calls
            raw = (tmp / "status" / "call-log.jsonl").read_text(
                encoding="utf-8")
            assert '"transport": "own-ring"' in raw and '"ok": true' in raw
            assert "akshara-fake" not in raw and "session-string" not in raw, \
                "neither the audio nor the session may ever be logged"

            # 2) an unanswered ring -> exit 1 (red run -> Agent O -> retry)
            #    (forced: the step-1 success opened the 36h window)
            orng._ring_engine = lambda m, t, i, h, s: \
                {"ok": False, "detail": "own ring not answered (nobody picked up)"}
            with patch.dict("os.environ", {"CALL_FORCE": "1"}):
                assert orng.main() == 1
            raw = (tmp / "status" / "call-log.jsonl").read_text(
                encoding="utf-8")
            assert '"ok": false' in raw and "not answered" in raw

            # 3) the 36h window now blocks a re-ring... and satisfies the
            #    SHARED call window (CallMeBot demotes to backup)
            engine_calls.clear()
            orng._ring_engine = fake_engine
            assert orng.main() == 0
            assert engine_calls == [], "a fresh ring must be blocked by the window"
            assert wc._last_call_age_hours() is not None \
                and wc._last_call_age_hours() < wc.SKIP_WINDOW_HOURS, \
                "an own-ring success must count as a placed call"
            assert wc._last_note_age_hours() is None, \
                "an own-ring success must NOT count as a voice note"

            # 4) CALL_FORCE bypasses the window (manual test calls)
            with patch.dict("os.environ", {"CALL_FORCE": "1"}):
                engine_calls.clear()
                assert orng.main() == 0
                assert len(engine_calls) == 1, \
                    "a forced run must bypass the 36h window"

            # 5) dry run: composes, sends nothing, logs nothing extra
            with patch.dict("os.environ", {"CALL_DRY_RUN": "1"}):
                engine_calls.clear()
                assert orng.main() == 0
                assert engine_calls == [], "a dry run must not place the ring"
        finally:
            orng._ring_engine = orig_engine
            orng._tts_engine = orig_tts
    print("own ring: injectable engine + credential guard + 36h shared "
          "window + CallMeBot backup semantics OK")


def main() -> int:
    gates_tmp = Path(tempfile.mkdtemp(prefix="pipeline-gates-"))
    test_quality_gates(gates_tmp)
    shutil.rmtree(gates_tmp, ignore_errors=True)
    agent_o_tmp = Path(tempfile.mkdtemp(prefix="pipeline-agent-o-"))
    test_agent_o(agent_o_tmp)
    shutil.rmtree(agent_o_tmp, ignore_errors=True)
    surgical_tmp = Path(tempfile.mkdtemp(prefix="pipeline-surgical-"))
    test_surgical_revision(surgical_tmp)
    shutil.rmtree(surgical_tmp, ignore_errors=True)
    quality_tmp = Path(tempfile.mkdtemp(prefix="pipeline-quality-"))
    test_quality_loop(quality_tmp)
    shutil.rmtree(quality_tmp, ignore_errors=True)
    review_tmp = Path(tempfile.mkdtemp(prefix="pipeline-review-"))
    test_weekly_review(review_tmp)
    shutil.rmtree(review_tmp, ignore_errors=True)
    call_tmp = Path(tempfile.mkdtemp(prefix="pipeline-call-"))
    test_weekly_call(call_tmp)
    shutil.rmtree(call_tmp, ignore_errors=True)
    note_tmp = Path(tempfile.mkdtemp(prefix="pipeline-note-"))
    test_voice_note(note_tmp)
    shutil.rmtree(note_tmp, ignore_errors=True)
    ring_tmp = Path(tempfile.mkdtemp(prefix="pipeline-ring-"))
    test_own_ring(ring_tmp)
    shutil.rmtree(ring_tmp, ignore_errors=True)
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
        assert len(stories) == 5, f"expected 5 stories, got {len(stories)}"        # Encryption at rest: files on disk carry the header and no plaintext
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
        # v1.33: winner weeks also record the numbers scorecard; and the
        # post-mortem correctly skips (nothing to fix)
        from pipeline import postmortem as _pm, quality as _q
        card = _q.latest_scorecard()
        assert card and card["winner"] == j["winner"], card
        assert "title" not in json.dumps(card).lower(), "scorecard must be title-free"
        pm = _pm.run_postmortem(llm)
        assert pm.get("skipped") and "winner" in pm["skipped"], pm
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
