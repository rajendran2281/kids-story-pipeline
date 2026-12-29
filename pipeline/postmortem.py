#!/usr/bin/env python3
"""Agent O's quality post-mortem: the root-cause meeting with the writer.

Runs only when a week's judge declared NO winner (nothing reached the
publication bar). The post-mortem reads the week's scorecard numbers
(dates + scores only, never story text), asks the model for a craft-level
diagnosis, and writes:
  - postmortem-<week>.md  : the full analysis (committed, title-free)
  - FOCUS.md             : the focus rules the Writer injects into its
                           outline prompt for the coming weeks

This is the learning loop that makes a refused week improve the next one.
"""
import datetime as _dt
import json
import logging
import os
import re
from pathlib import Path

from . import prompts, quality
from . import status as status_mod
from .status import today_ist

log = logging.getLogger("postmortem")


def _scrub(md: str) -> str:
    """Keep the record title-free: drop any line that names a story/book
    title (belt and braces on top of the craft-only prompt), cap length."""
    keep = []
    for line in md.splitlines():
        if re.search(r"(?i)title", line):
            log.warning("dropping a line from the post-mortem (title mention)")
            continue
        keep.append(line)
    return "\n".join(keep).strip()[:6000]


def _focus_rules(md: str) -> str:
    """Extract the 'Focus rules' section (or fall back to bullets)."""
    m = re.search(r"(?im)^##\s*focus[^\n]*\n(.*?)(?=\n##\s|\Z)", md)
    if m:
        return m.group(1).strip()
    bullets = [ln for ln in md.splitlines() if ln.lstrip().startswith(("- ", "* "))]
    return "\n".join(bullets).strip()


def run_postmortem(llm) -> dict:
    """Analyze the latest refused week and update the writer's focus."""
    card = quality.latest_scorecard()
    if not card:
        return {"skipped": "no weekly scorecard yet - nothing to review"}
    week = card.get("week", "?")
    if card.get("winner"):
        return {"skipped": f"week {week} has a winner - no post-mortem needed"}
    if quality.postmortem_path(week).exists():
        return {"skipped": f"week {week} already has a post-mortem"}
    stories = card.get("stories", [])
    if not stories:
        return {"skipped": f"week {week}: no stories scored (all quarantined); "
                           "the post-mortem needs scores to analyze"}

    best = max(int(s["total"]) for s in stories)
    avgs = quality.averages(card)
    averages_block = "\n".join(f"- {k}: {v:.1f}/10"
                               for k, v in sorted(avgs.items(),
                                                  key=lambda x: x[1]))
    rows_block = "\n".join(f"- story-{s['date']}: {int(s['total'])}/100"
                           for s in stories)

    log.info("post-mortem for week %s: best %d/100 vs gate %d/100",
             week, best, card.get("gate", 0))
    md = llm.chat(prompts.POSTMORTEM_SYSTEM, prompts.POSTMORTEM_USER.format(
        gate=card.get("gate", 0), best=best, story_gate=75,
        averages=averages_block, rows=rows_block))
    md = _scrub(md)
    if len(md) < 80:
        return {"error": f"post-mortem output too short ({len(md)} chars); "
                         "not saving - run again"}

    path = quality.postmortem_path(week)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Quality Post-Mortem - week {week}\n\n"
                    f"Best score {best}/100 vs publication bar "
                    f"{card.get('gate', '?')}/100.\n\n{md}\n",
                    encoding="utf-8")
    rules = _focus_rules(md)
    n_rules = len([ln for ln in rules.splitlines() if ln.lstrip().startswith(("- ", "* "))])
    if rules:
        quality.save_focus(rules)
        log.info("writer FOCUS.md updated (%d rules)", n_rules)
    return {"week": week, "best": best, "gate": card.get("gate", 0),
            "focus": str(quality.focus_path()), "rules": n_rules,
            "file": str(path)}


def _status_dir() -> Path:
    """Status dir resolved at CALL time (tests swap PIPELINE_DATA_DIR)."""
    return Path(os.environ.get("PIPELINE_DATA_DIR",
                               str(status_mod.DATA_DIR))) / "status"


def _ops_summary(days: int = 7) -> tuple[str, int]:
    """Title-free operational record of the past week: incidents, retry
    reruns and status-call outcomes. Returns (text block, incident count).
    Robust by design: a missing or unreadable log is never fatal."""
    cutoff = today_ist() - _dt.timedelta(days=days)
    lines: list[str] = []
    incidents = 0

    def _recent(path):
        try:
            if not path.exists():
                return []
            out = []
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                ts = str(rec.get("date_ist") or rec.get("ts", ""))[:10]
                if ts and ts >= cutoff.isoformat():
                    out.append(rec)
            return out
        except OSError:
            return []

    for rec in _recent(_status_dir() / status_mod.INCIDENTS_FILE):
        incidents += 1
        lines.append(f"- incident ({rec.get('agent', '?')} in "
                     f"{rec.get('workflow', '?')}): "
                     f"{str(rec.get('reason', ''))[:160]}")
    reruns = _recent(_status_dir() / status_mod.RERUN_LOG_FILE)
    if reruns:
        lines.append(f"- {len(reruns)} failed run(s) re-tried this week")
    calls = _recent(_status_dir() / "call-log.jsonl")
    for rec in calls:
        ok = "delivered" if rec.get("ok") else "failed"
        lines.append(f"- status call {ok}"
                     + (f" ({str(rec.get('detail', ''))[:80]})"
                        if not rec.get("ok") and rec.get("detail") else ""))
    if not lines:
        lines.append("- none: a clean operational week")
    return "\n".join(lines), incidents


def _cap_rules(rules: list, cap: int = 6) -> list:
    """Keep the focus list small: max `cap` short imperative rules."""
    out, seen = [], set()
    for r in rules:
        r = _scrub(str(r)).lstrip("-* ").strip()
        if not r or len(r) < 8 or r.lower() in seen:
            continue
        seen.add(r.lower())
        out.append(f"- {r}")
        if len(out) >= cap:
            break
    return out


def run_weekly_review(llm) -> dict:
    """Agent O's weekly ops review for a WINNING week (v1.41): discuss the
    incidents, retries and call outcomes of the week, read the craft trend,
    curate the writer's FOCUS rules, and record recommended actions for
    the human owner. Writes review-<week>.md (committed, title-free) and
    appends a summary to data/status/orchestrator-log.jsonl."""
    card = quality.latest_scorecard()
    if not card:
        return {"skipped": "no weekly scorecard yet - nothing to review"}
    week = card.get("week", "?")
    if quality.review_path(week).exists():
        return {"skipped": f"week {week} already reviewed"}
    stories = card.get("stories", [])
    if not card.get("winner") or not stories:
        return {"skipped": f"week {week} has no winner - run the post-mortem"}
    best = max(int(s["total"]) for s in stories)
    avgs = quality.averages(card)
    averages_block = "\n".join(f"- {k}: {v:.1f}/10"
                              for k, v in sorted(avgs.items(),
                                                 key=lambda x: x[1]))
    rows_block = "\n".join(f"- story-{s['date']}: {int(s['total'])}/100"
                           for s in stories)
    ops, incidents = _ops_summary()
    focus = quality.focus_text() or "- no focus rules yet"
    log.info("weekly review for week %s: best %d/100, %d incident(s)",
             week, best, incidents)
    out = llm.json_chat(prompts.REVIEW_SYSTEM, prompts.REVIEW_USER.format(
        week=week, best=best, gate=int(card.get("gate", 0)),
        averages=averages_block, rows=rows_block, ops=ops, focus=focus))
    review = _scrub(str(out.get("review", "")))
    if len(review) < 60:
        return {"error": f"weekly review output too short ({len(review)} "
                         "chars); not saving - run again"}
    rules = _cap_rules(list(out.get("focus_rules", [])))
    if not rules:
        rules = [ln for ln in focus.splitlines()
                 if ln.lstrip().startswith(("-", "*"))][:6]
    actions = [ _scrub(str(a)).lstrip("-* ").strip()[:200]
                for a in out.get("actions", []) if str(a).strip()][:6]

    path = quality.review_path(week)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (f"# Weekly Review - week {week}\n\n"
            f"Best score {best}/100, publication bar "
            f"{int(card.get('gate', 0))}/100. {incidents} incident(s).\n\n"
            f"{review}\n\n## Focus rules for next week\n"
            + "\n".join(rules) + "\n")
    if actions:
        body += ("\n## Recommended actions for the owner\n"
                 + "\n".join(f"- {a}" for a in actions) + "\n")
    path.write_text(body, encoding="utf-8")
    if rules:
        quality.save_focus("\n".join(rules))
        log.info("writer FOCUS.md updated (%d rules)", len(rules))
    rec = {"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(
                timespec="seconds"),
           "week": week, "mode": "review", "incidents": incidents,
           "focus_rules": len(rules), "actions": len(actions)}
    log_path = _status_dir() / "orchestrator-log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return {"week": week, "mode": "review", "best": best,
            "incidents": incidents,
            "focus": str(quality.focus_path()), "rules": len(rules),
            "actions": actions, "file": str(path)}


def run(llm) -> dict:
    """Agent O's weekly meeting, whichever shape the week took: a refused
    week gets the root-cause post-mortem, a winning week gets the ops
    review. Either way the writer's FOCUS.md is refreshed."""
    card = quality.latest_scorecard()
    if not card:
        return {"skipped": "no weekly scorecard yet - nothing to review"}
    if card.get("winner"):
        return run_weekly_review(llm)
    return run_postmortem(llm)
