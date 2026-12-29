#!/usr/bin/env python3
"""Kids Story Publishing Pipeline - CLI entrypoint.

Usage:
    python run_agent.py write    [--date YYYY-MM-DD] [--force]   Mon-Fri: research + write
    python run_agent.py judge                                    Saturday: select the best story
    python run_agent.py produce                                  Sunday: build the KDP eBook
    python run_agent.py bundle                                  1st of month: monthly anthology
    python run_agent.py postmortem      Agent O weekly meeting: review (winner) or post-mortem (refused)
    python run_agent.py auto                                     pick the right agent for today
    python run_agent.py test                                     offline dry-run (no API, no model)
    python run_agent.py export [DIR]                            backup: decrypt stories to plaintext

Scheduling (crontab, IST server time = server local time assumed; see crontab.example):
    0 9 * * 1-5  cd /opt/kids-story-pipeline && venv/bin/python run_agent.py write
    0 9 * * 6    cd /opt/kids-story-pipeline && venv/bin/python run_agent.py judge
    0 9 * * 0    cd /opt/kids-story-pipeline && venv/bin/python run_agent.py produce
"""
import argparse
import datetime as dt
import logging
import sys

from pipeline import bundler, config, judge as judge_mod, postmortem, producer as producer_mod
from pipeline import storage, writer
from pipeline.llm import LLM
from pipeline.search import Researcher, format_research


def setup_logging(cfg: dict) -> None:
    cfg["paths"]["logs"].mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(cfg["paths"]["logs"] / "pipeline.log", encoding="utf-8"),
        ])


def cmd_write(cfg: dict, date: dt.date, force: bool) -> int:
    if date.weekday() >= 5 and not force:
        print(f"{date} is a weekend: the writer rests. Use --force to override.")
        return 0
    llm = LLM(cfg)
    if not llm.healthy():
        print(f"Ollama is not reachable at {cfg['ollama']['host']} - start it first "
              f"(ollama serve) and pull a model (ollama pull {cfg['ollama']['model']}).")
        return 2
    result = writer.write_story(llm, Researcher(cfg), cfg, date, force=force)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    print(f"Story saved: {result['file']}")
    print(f"Words: {result['words']} | dialogue share: {result['dialogue_share']:.0%}")
    print("Title, theme and pitch are sealed inside the encrypted story file;")
    print("run the Export Story Backup workflow to read them.")
    return 0


def cmd_judge(cfg: dict, date: dt.date) -> int:
    llm = LLM(cfg)
    if not llm.healthy():
        print("Ollama is not reachable - start it first.")
        return 2
    result = judge_mod.judge_week(llm, cfg, date)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    print(f"Weekly winner: {result['winner']} ({result['total']}/100) - "
          f"record: {result['record']}")
    for r in sorted(result["scores"], key=lambda x: -x["total"]):
        print(f"  {r['file']}: {r['total']}/100")
    return 0


def cmd_produce(cfg: dict, date: dt.date) -> int:
    llm = LLM(cfg)
    if not llm.healthy():
        print("Ollama is not reachable - start it first.")
        return 2
    result = producer_mod.produce_book(llm, cfg, date)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    print(f"Book package: {result['book_dir']}")
    print("EPUB: inside the sealed package (name contains the title)")
    print(f"Cover: {result['cover']}")
    print(f"Compliance: {'PASS' if result['compliance_pass'] else 'FAIL'}")
    return 0 if result["compliance_pass"] else 1


def cmd_review(cfg: dict, date: dt.date) -> int:
    """Agent O's own review of the latest finished book (pre-CEO gate)."""
    llm = LLM(cfg)
    if not llm.healthy():
        print("Ollama is not reachable - start it first.")
        return 2
    result = producer_mod.review_book(llm, cfg, date)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    print(f"Review verdict: {result['verdict']} ({result['total']}/100) - "
          f"{result['book_dir']}")
    for r in result["reasons"]:
        print(f"  - {r}")
    return 0 if result["verdict"] == "PASS" else 1


def cmd_postmortem(cfg: dict, date: dt.date) -> int:
    """Agent O's weekly meeting: on a refused week the root-cause
    post-mortem; on a winning week the ops review (incidents, retries,
    call outcomes). Either way the writer's FOCUS.md is refreshed."""
    llm = LLM(cfg)
    if not llm.healthy():
        print("Ollama is not reachable - start it first.")
        return 2
    result = postmortem.run(llm)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    if result.get("error"):
        print(result["error"])
        return 1
    if result.get("mode") == "review":
        print(f"weekly review for week {result['week']}: best "
              f"{result['best']}/100, {result['incidents']} incident(s)")
        print(f"writer focus updated ({result['rules']} rules) "
              f"-> {result['focus']}")
        for a in result.get("actions", []):
            print(f"recommended action: {a}")
        return 0
    print(f"post-mortem for week {result['week']}: best {result['best']}/100 "
          f"vs bar {result['gate']}/100")
    print(f"writer focus updated ({result['rules']} rules) -> {result['focus']}")
    return 0


def cmd_bundle(cfg: dict, date: dt.date) -> int:
    result = bundler.bundle_month(cfg, date)
    if result.get("skipped"):
        print(result["skipped"])
        return 0
    print(f"Bundle: {result['book_dir']}")
    print("EPUB: inside the sealed package (name contains the title)")
    print(f"Stories: {', '.join(result['stories'])} ({result['words']:,} words total)")
    print(f"Compliance: {'PASS' if result['compliance_pass'] else 'FAIL'}")
    return 0 if result["compliance_pass"] else 1


def cmd_export(cfg: dict, out_dir: str | None) -> int:
    """Backup command: decrypt the story archive into plaintext markdown files."""
    from pathlib import Path
    stories = sorted(cfg["paths"]["stories"].glob("story-*.md"))
    if not stories:
        logging.warning("no stories found in the archive")
        return 0
    out = Path(out_dir) if out_dir else Path(f"story-backup-{storage.today_ist().isoformat()}")
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for p in stories:
        parsed = storage.parse_story(p)   # decrypts via STORY_KEY when needed
        meta = parsed["metadata"]
        block = "\n".join(f"{k.title()}: {v}" for k, v in meta.items())
        (out / p.name).write_text(
            f"{block}\n\n---\n\n{parsed['body']}\n", encoding="utf-8")
        n += 1
    print(f"backup: {n} stories exported as plaintext to {out}/")
    print("keep this folder somewhere safe (your PC or an encrypted drive); "
          "the repo archive stays encrypted.")
    return 0


def cmd_auto(cfg: dict, date: dt.date) -> int:
    wd = date.weekday()  # 0=Mon ... 6=Sun
    if wd <= 4:
        return cmd_write(cfg, date, force=False)
    if wd == 5:
        return cmd_judge(cfg, date)
    return cmd_produce(cfg, date)


def cmd_test(cfg: dict) -> int:
    """Offline dry-run: storage, EPUB builder, compliance gate. No Ollama, no GPU."""
    from pipeline import epub
    import json
    from pathlib import Path
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="pipeline-test-"))
    stories_dir = tmp / "stories"
    stories_dir.mkdir()
    text = "\n\n".join([f"Paragraph {i} of the test story. " + ("word " * 60)
                        for i in range(40)])
    text = text.replace("Paragraph 2 of", '"Dialogue!" said the kid.\n\nParagraph 2 of') \
        + "\n\n* * *\n\n" + "Second scene with more words " * 80
    meta = {"title": "Test Story", "date": "2026-12-21", "theme": "courage",
            "reading age": "9-12"}
    p = storage.save_story(stories_dir, dt.date(2026, 12, 21), meta, text)
    parsed = storage.parse_story(p)
    assert parsed["metadata"]["title"] == "Test Story", "metadata roundtrip failed"
    assert storage.word_count(parsed["body"]) > 2000, "word count wrong"
    assert len(storage.recent_themes(stories_dir, ref=dt.date(2026, 12, 21))) == 1
    print("storage: OK")

    b = epub.EpubBuilder("Test Story", "Rajendran Subramaniam", description="pitch")
    b.add_doc("titlepage", "title.xhtml", epub.xhtml_page("Test Story",
             "<h1 class='title'>Test Story</h1>"), "Test Story")
    for i in range(5):
        body = f"<h2 class='chapter'>Chapter {i+1}</h2>" + epub.paragraphs(text[:2000])
        b.add_doc(f"ch{i+1}", f"ch{i+1}.xhtml", epub.xhtml_page(f"Chapter {i+1}", body),
                  f"Chapter {i+1}")
    out = tmp / "test.epub"
    b.write(str(out))
    import zipfile
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert names[0] == "mimetype", "mimetype must be first"
        assert z.read("mimetype") == b"application/epub+zip"
        assert z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert "OEBPS/content.opf" in names and "OEBPS/nav.xhtml" in names
    print("epub: OK")
    print(f"all tests passed (artifacts in {tmp})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Kids Story Publishing Pipeline")
    ap.add_argument("command", choices=["write", "judge", "produce", "review",
                                        "postmortem", "bundle", "auto", "test", "export"])
    ap.add_argument("target", nargs="?", default=None,
                    help="for export: output directory (default: story-backup-YYYY-MM-DD)")
    ap.add_argument("--date", help="override today's date (YYYY-MM-DD)", default=None)
    ap.add_argument("--force", action="store_true",
                    help="write even if a story exists or it is a weekend")
    ap.add_argument("--config", default=None, help="path to config.yaml")
    args = ap.parse_args()

    cfg = config.load_config(args.config)
    config.ensure_dirs(cfg)
    setup_logging(cfg)

    date = dt.date.fromisoformat(args.date) if args.date else storage.today_ist()
    if args.command == "test":
        return cmd_test(cfg)
    if args.command == "write":
        return cmd_write(cfg, date, args.force)
    if args.command == "judge":
        return cmd_judge(cfg, date)
    if args.command == "produce":
        return cmd_produce(cfg, date)
    if args.command == "review":
        return cmd_review(cfg, date)
    if args.command == "postmortem":
        return cmd_postmortem(cfg, date)
    if args.command == "bundle":
        return cmd_bundle(cfg, date)
    if args.command == "export":
        return cmd_export(cfg, args.target)
    return cmd_auto(cfg, date)


if __name__ == "__main__":
    sys.exit(main())
