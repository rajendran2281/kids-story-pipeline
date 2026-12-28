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
import logging
import re

from . import prompts, quality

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
