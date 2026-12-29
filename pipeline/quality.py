#!/usr/bin/env python3
"""The factory's quality office (v1.33): Agent O's root-cause loop.

When the weekly judge cannot declare a winner (no story reached the
publication bar), the week's scorecard numbers are saved here, Agent O runs
a post-mortem meeting with the writing team, and the writer receives
craft-level focus guidance (FOCUS.md) for the coming week.

Title-free by construction: every record stores story IDs (dates) and
NUMBERS only - no titles, no story text, no verdicts - so these files are
safe to commit to the public repo (KDP web-safety).
"""
import datetime as _dt
import json
import os
from pathlib import Path

FOCUS_FILE = "FOCUS.md"


def _quality_dir() -> Path:
    """Resolved at CALL time (not import time) so isolated test workspaces
    and the runner both see the right data root."""
    data = Path(os.environ.get("PIPELINE_DATA_DIR",
                               Path(__file__).resolve().parent.parent / "data"))
    return data / "quality"


def week_name(ref: _dt.date) -> str:
    iso = ref.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def scorecard_path(week: str) -> Path:
    return _quality_dir() / f"week-{week}.json"


def postmortem_path(week: str) -> Path:
    return _quality_dir() / f"postmortem-{week}.md"


def review_path(week: str) -> Path:
    """Agent O's weekly ops review (winning weeks; v1.41)."""
    return _quality_dir() / f"review-{week}.md"


def focus_path() -> Path:
    return _quality_dir() / FOCUS_FILE


def save_scorecard(ref: _dt.date, scored: list, winner: str | None,
                   gate: int, quarantined: int = 0) -> dict:
    """Persist the week's rubric numbers (both on winner weeks and refused
    weeks). Cleaned entries only: dates + numbers."""
    card = {
        "week": week_name(ref),
        "winner": winner,          # story-YYYY-MM-DD or None on refusal
        "gate": int(gate),
        "scored": len(scored),
        "quarantined": int(quarantined),
        "stories": [{"date": r["date"], "total": int(r["total"]),
                     "scores": {k: int(v) for k, v in (r.get("scores") or {}).items()}}
                    for r in scored],
    }
    _quality_dir().mkdir(parents=True, exist_ok=True)
    scorecard_path(card["week"]).write_text(
        json.dumps(card, indent=1) + "\n", encoding="utf-8")
    return card


def latest_scorecard() -> dict | None:
    """The most recent week scorecard (ISO-flip safe: works off files)."""
    qdir = _quality_dir()
    if not qdir.exists():
        return None
    cards = sorted(qdir.glob("week-*.json"))
    if not cards:
        return None
    try:
        return json.loads(cards[-1].read_text(encoding="utf-8"))
    except ValueError:
        return None


def averages(card: dict) -> dict:
    """Per-criterion average across the week's stories (1-10 scale)."""
    crit: dict = {}
    for s in card.get("stories", []):
        for k, v in (s.get("scores") or {}).items():
            crit.setdefault(k, []).append(int(v))
    return {k: sum(v) / len(v) for k, v in crit.items()}


def weak_criteria(card: dict, threshold: float = 7.0) -> list:
    """Criteria the week was weakest at, worst first."""
    avgs = averages(card)
    return sorted(((round(v, 1), k) for k, v in avgs.items() if v <= threshold),
                  key=lambda x: x[0])


def focus_text() -> str:
    """The writer's editorial focus for the coming week ("" if none)."""
    p = focus_path()
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8").strip()[:4000]


def save_focus(text: str) -> Path:
    _quality_dir().mkdir(parents=True, exist_ok=True)
    focus_path().write_text(text.strip() + "\n", encoding="utf-8")
    return focus_path()
