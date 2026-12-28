#!/usr/bin/env python3
"""Agent O's operations office: incident log + daily morning meeting.

Every production agent reports failures HERE (one JSON line per incident,
committed to the repo by the failing workflow itself). Every night Agent O
(the Factory Status Report workflow) reads this log, diagnoses each incident
against a rulebook of known failure signatures, restarts the failed runs it is
allowed to restart, flags anything that needs the CEO, and reviews the last
7 days for repeating patterns.

Design constraints (deliberate):
- STDLIB ONLY and zero imports from the rest of the pipeline: this module must
  work inside a workflow whose pip install or model setup already failed,
  because reporting a failure must be the most reliable step of the day.
- Title-free by construction: reasons are short scrubbed log signatures;
  story titles never appear in logs, and scrub() caps everything at 300 chars.
- Runs as a module (``from pipeline import status``) and as a script
  (``python3 pipeline/status.py log --agent W ...``).
"""
import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

DATA_DIR = Path(os.environ.get("PIPELINE_DATA_DIR",
                                Path(__file__).resolve().parent.parent / "data"))
STATUS_DIR = DATA_DIR / "status"
INCIDENTS_FILE = "incidents.jsonl"
RERUN_LOG_FILE = "rerun-log.jsonl"

# gh workflow name -> agent letter (the factory org chart)
AGENTS = {
    "W": "Writer",
    "J": "Judge",
    "P": "Producer",
    "B": "Bundler",
    "O": "Agent O (book reviewer)",
}
WORKFLOW_AGENT = {
    "Daily Story Writer": "W",
    "Weekly Story Judge": "J",
    "KDP Book Producer": "P",
    "Monthly Story Bundler": "B",
    "Sunday Book Review": "O",
}
# Which weekdays (0=Mon .. 6=Sun) each agent is expected to produce
EXPECTED_WEEKDAYS = {"W": {0, 1, 2, 3, 4}, "J": {5}, "P": {6}, "O": {6}}

# ---------------------------------------------------------------------------
# The diagnosis rulebook: failure signature -> cause, fix, recovery path.
# Recovery: RERUN   = transient, Agent O may restart the failed run tonight
#           HUMAN   = needs the CEO (Rajendran); Agent O only escalates
#           DESIGNED= the gate did its job; nobody should "fix" this
# ---------------------------------------------------------------------------
KNOWN_ISSUES = [
    (r"timed?[\s-]?out|timeout|context deadline",
     "LLM call exceeded the per-call timeout (qwen2.5:14b writes ~1 token/second "
     "on the free runner)",
     "Transient: a fresh runner usually finishes. Agent O restarts the failed run; "
     "the retry/backstop triggers cover it too. If it repeats weekly, lower "
     "OLLAMA_MODEL to qwen2.5:7b (~2x faster) or shorten the prompt.",
     "RERUN"),
    (r"no space|disk quota|out of memory|cannot allocate|killed",
     "Runner resource exhaustion (disk or RAM)",
     "Transient: the model caches keep the 9 GB pull off the disk; Agent O "
     "restarts on a fresh runner.",
     "RERUN"),
    (r"shutdown signal|runner|cancelled|out of capacity|interrupted",
     "Free runner reclaimed or job cancelled mid-run",
     "Nothing wrong with the pipeline: GitHub reclaims free runners under load. "
     "Agent O restarts the run; guards make the re-run cheap.",
     "RERUN"),
    (r"ollama|connection refused|connection reset|api/tags|pull|curl",
     "Ollama setup or model download failed",
     "Transient network/setup issue. Agent O restarts the run; the Ollama cache "
     "avoids most re-downloads.",
     "RERUN"),
    (r"story_key|decrypt|encrypt|cipher|ciphertext|plaintext",
     "Encryption problem (STORY_KEY missing, wrong, or rotated)",
     "HUMAN ACTION: verify the STORY_KEY secret matches the key that encrypted "
     "the archive. Never commit plaintext stories to the public repo.",
     "HUMAN"),
    (r"gate|score|quality|winner gate|story gate|rejected",
     "Quality gate rejected the output (by design)",
     "No fix wanted: the gates keep weak stories and broken books out of the "
     "archive and off KDP.",
     "DESIGNED"),
]
DEFAULT_ISSUE = (
    "Unclassified failure",
    "Open the run URL and read the log. If the same signature repeats, add it "
    "to KNOWN_ISSUES in pipeline/status.py so Agent O learns it.",
    "RERUN",
)


def now_ist() -> _dt.datetime:
    return _dt.datetime.now(IST)


def today_ist() -> _dt.date:
    return now_ist().date()


def scrub(text: object, limit: int = 300) -> str:
    """One short line, no control characters, capped length (title-free)."""
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    return line[:limit]


def classify(reason: str) -> dict:
    """Match a failure signature against the rulebook."""
    for pattern, cause, fix, recovery in KNOWN_ISSUES:
        if re.search(pattern, reason or "", re.I):
            return {"cause": cause, "fix": fix, "recovery": recovery}
    return {"cause": DEFAULT_ISSUE[0], "fix": DEFAULT_ISSUE[1],
            "recovery": DEFAULT_ISSUE[2]}


# ---------------------------------------------------------------------------
# The incident log (each agent's way of raising its hand)
# ---------------------------------------------------------------------------
def log_incident(agent: str, workflow: str, reason: str, run_url: str = "",
                 status_dir: Path | None = None) -> dict:
    """Append one incident. Called by the failing workflow itself, so this
    must never raise on bad input: scrub everything."""
    status_dir = Path(status_dir) if status_dir else STATUS_DIR
    rec = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "date_ist": today_ist().isoformat(),
        "agent": scrub(agent, 4),
        "workflow": scrub(workflow, 60),
        "reason": scrub(reason),
        "run_url": scrub(run_url),
    }
    status_dir.mkdir(parents=True, exist_ok=True)
    with (status_dir / INCIDENTS_FILE).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def load_incidents(days: int = 7, status_dir: Path | None = None) -> list:
    """Recent incidents, oldest first. Bad lines are skipped, never fatal."""
    status_dir = Path(status_dir) if status_dir else STATUS_DIR
    path = status_dir / INCIDENTS_FILE
    if not path.exists():
        return []
    cutoff = (today_ist() - _dt.timedelta(days=days - 1)).isoformat()
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if str(rec.get("date_ist", "")) >= cutoff:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# The morning meeting: attendance, diagnosis, self-healing, prevention
# ---------------------------------------------------------------------------
def parse_runs(runs_path) -> list:
    """gh run list --json output -> list of run dicts. Missing file = []."""
    p = Path(runs_path) if runs_path else None
    if not p or not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def _run_date_ist(created_at: str):
    try:
        return _dt.datetime.fromisoformat(
            str(created_at).replace("Z", "+00:00")).astimezone(IST).date()
    except ValueError:
        return None


def attendance(runs: list, today=None) -> dict:
    """Latest run conclusion per agent letter for today (IST)."""
    today = today or today_ist()
    latest: dict = {}
    for r in runs:
        agent = WORKFLOW_AGENT.get(str(r.get("workflowName", "")), "?")
        if agent == "?":
            continue
        if _run_date_ist(r.get("createdAt", "")) != today:
            continue
        prev = latest.get(agent)
        if prev is None or str(r.get("createdAt", "")) >= str(prev.get("createdAt", "")):
            latest[agent] = r
    return latest


def _already_restarted(run_id: str, status_dir: Path) -> bool:
    path = status_dir / RERUN_LOG_FILE
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            if json.loads(line).get("run_id") == run_id:
                return True
        except ValueError:
            continue
    return False


def plan_reruns(incidents: list, runs: list, status_dir: Path,
                present: dict | None = None) -> list:
    """Failed runs Agent O may restart tonight: transient cause, failed
    conclusion confirmed, the agent has NOT already succeeded in a later
    run today, and never restarted before. Bookkeeping is written
    immediately so a crash cannot re-issue the same restart tomorrow."""
    reruns, seen = [], set()
    for inc in incidents:
        cls = classify(inc.get("reason", ""))
        if cls["recovery"] != "RERUN":
            continue
        agent = str(inc.get("agent", ""))
        latest = (present or {}).get(agent)
        if latest is not None and latest.get("conclusion") == "success":
            continue  # the agent recovered on its own in a later run
        m = re.search(r"/runs/(\d+)", str(inc.get("run_url", "")))
        run_id = m.group(1) if m else ""
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        if _already_restarted(run_id, status_dir):
            continue
        confirmed = any(str(r.get("databaseId")) == run_id
                        and r.get("conclusion") == "failure" for r in runs)
        if not confirmed:
            continue
        reruns.append({"run_id": run_id, "workflow": inc.get("workflow", ""),
                       "agent": inc.get("agent", "")})
        status_dir.mkdir(parents=True, exist_ok=True)
        with (status_dir / RERUN_LOG_FILE).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"date_ist": today_ist().isoformat(),
                                 "run_id": run_id,
                                 "workflow": inc.get("workflow", "")}) + "\n")
    return reruns


def render_meeting(runs_path, status_dir: Path | None = None,
                   today=None) -> tuple:
    """The full morning meeting report. Returns (markdown, rerun_ids).
    Read-only for the factory's story data; writes only ops bookkeeping."""
    status_dir = Path(status_dir) if status_dir else STATUS_DIR
    today = today or today_ist()
    runs = parse_runs(runs_path)
    week = load_incidents(days=7, status_dir=status_dir)
    today_str = today.isoformat()
    last24 = [i for i in week if str(i.get("date_ist")) == today_str]
    present = attendance(runs, today=today)

    L = []
    L.append(f"## Agent O - Factory Morning Meeting ({today:%A %Y-%m-%d} IST)")
    L.append("")
    L.append("### 1. Attendance (each agent's latest run today)")
    for agent in ("W", "J", "P", "B", "O"):
        name = AGENTS[agent]
        r = present.get(agent)
        if r is not None:
            c = str(r.get("conclusion") or "RUNNING").lower()
            mark = {"success": "OK", "failure": "FAILED",
                    "cancelled": "CANCELLED", "startup_failure": "FAILED"}.get(c, c.upper())
            L.append(f"- {name} ({agent}): {mark}")
            continue
        if agent == "B":
            if today.day <= 2:
                L.append(f"- {name} ({agent}): NO RUN YET - monthly window is "
                         "the 1st-2nd; Agent O restarts the failed run.")
            else:
                L.append(f"- {name} ({agent}): not scheduled (1st-2nd of the month only).")
        elif today.weekday() in EXPECTED_WEEKDAYS[agent]:
            L.append(f"- {name} ({agent}): NO RUN TODAY - GitHub may have "
                     "dropped the schedule; retry/backstop triggers remain.")
        else:
            L.append(f"- {name} ({agent}): resting (not scheduled on {today:%A}).")

    L.append("")
    L.append("### 2. Incidents in the last 24h (with Agent O's diagnosis)")
    if not last24:
        L.append("- none. Clean production day.")
    for inc in last24:
        cls = classify(inc.get("reason", ""))
        who = AGENTS.get(str(inc.get("agent")), inc.get("agent"))
        L.append(f"- {who} / {inc.get('workflow', '?')}")
        L.append(f"  - CAUSE: {cls['cause']}")
        L.append(f"  - FIX: {cls['fix']}")
        L.append(f"  - RECOVERY: {cls['recovery']}   RUN: {inc.get('run_url') or '(n/a)'}")

    reruns = plan_reruns(last24, runs, status_dir, present=present)
    L.append("")
    L.append("### 3. Self-healing actions Agent O is taking now")
    if reruns:
        for r in reruns:
            L.append(f"- RESTARTING failed run {r['run_id']} ({r['workflow']}) - "
                     "guards make the re-run safe.")
    else:
        L.append("- nothing to restart (no transient failures today).")
    for inc in last24:
        cls = classify(inc.get("reason", ""))
        agent = str(inc.get("agent", ""))
        latest = present.get(agent)
        if cls["recovery"] == "RERUN" and latest is not None \
                and latest.get("conclusion") == "success":
            L.append(f"- {AGENTS.get(agent, agent)}'s later run succeeded on its "
                     "own - no restart needed.")
    for inc in last24:
        cls = classify(inc.get("reason", ""))
        m = re.search(r"/runs/(\d+)", str(inc.get("run_url", "")))
        if cls["recovery"] == "RERUN" and m and _already_restarted(m.group(1), status_dir) \
                and not any(r["run_id"] == m.group(1) for r in reruns):
            L.append(f"- run {m.group(1)} failed AGAIN after Agent O's earlier restart - "
                     "not restarting twice; the CEO should read the log.")

    L.append("")
    L.append("### 4. Prevention review (last 7 days)")
    counts: dict = {}
    for inc in week:
        cls = classify(inc.get("reason", ""))
        key = (str(inc.get("agent")), cls["cause"])
        counts[key] = counts.get(key, 0) + 1
    repeating = sorted(((n, a, c) for (a, c), n in counts.items() if n >= 2),
                       reverse=True)
    if not week:
        L.append("- no incidents recorded in the last 7 days.")
    elif not repeating:
        L.append(f"- {len(week)} incident(s) in 7 days; no repeating pattern.")
    else:
        for n, agent, cause in repeating:
            L.append(f"- RECURRING ({n}x in 7 days): {AGENTS.get(agent, agent)} - "
                     f"{cause} Fix the root cause before it bites again "
                     "(timeout, model size, or workflow change).")

    L.append("")
    L.append("### 5. Escalation to the CEO (human action needed)")
    escalations = []
    for inc in last24:
        cls = classify(inc.get("reason", ""))
        if cls["recovery"] == "HUMAN":
            escalations.append(f"- {AGENTS.get(str(inc.get('agent')), inc.get('agent'))}: "
                               f"{cls['fix']}  RUN: {inc.get('run_url') or '(n/a)'}")
    L.extend(escalations or ["- none. The factory can heal itself today."])

    # v1.33 quality watch: did the judge clear the publication bar this week,
    # and did the post-mortem teach the writer if not?
    L.append("")
    L.append("### 6. Quality watch (publication bar)")
    qdir = Path(os.environ.get("PIPELINE_DATA_DIR", DATA_DIR)) / "quality"
    cards = sorted(qdir.glob("week-*.json")) if qdir.exists() else []
    if not cards:
        L.append("- no weekly scorecards yet (first judge run: Saturday).")
    else:
        try:
            card = json.loads(cards[-1].read_text(encoding="utf-8"))
        except ValueError:
            card = None
        if not card:
            L.append("- latest scorecard unreadable - inspect data/quality/.")
        else:
            week = card.get("week", "?")
            gate = card.get("gate", "?")
            stories = card.get("stories", [])
            best = max((int(s.get("total", 0)) for s in stories), default=0)
            if card.get("winner"):
                L.append(f"- week {week}: WINNER {card['winner']} "
                         f"(best {best}/100 vs bar {gate}/100). On track.")
            else:
                L.append(f"- week {week}: REFUSED - best {best}/100 vs bar "
                         f"{gate}/100, {len(stories)} stories scored, "
                         f"{card.get('quarantined', 0)} quarantined.")
                crit: dict = {}
                for s in stories:
                    for k, v in (s.get("scores") or {}).items():
                        crit.setdefault(k, []).append(int(v))
                weak = sorted(((round(sum(v) / len(v), 1), k)
                                for k, v in crit.items() if sum(v) / len(v) <= 7))
                if weak:
                    L.append("  - weak criteria: "
                             + ", ".join(f"{k} ({a})" for a, k in weak))
                pm = qdir / f"postmortem-{week}.md"
                if pm.exists():
                    focus = (qdir / "FOCUS.md").exists()
                    L.append(f"  - post-mortem done ({pm.name}); writer focus "
                             f"{'updated for the coming week' if focus else 'MISSING - rerun the post-mortem'}.")
                else:
                    L.append("  - POST-MORTEM MISSING - run the "
                             "'Quality Post-Mortem' workflow (Actions tab) so "
                             "next week's writing improves.")
    return "\n".join(L), [r["run_id"] for r in reruns]


# ---------------------------------------------------------------------------
# CLI: python3 pipeline/status.py log --agent W --workflow "..." \
#          --reason "..." --run-url "..."
# Works with bare python3, no pip install, no config, no Ollama.
# ---------------------------------------------------------------------------
def _cli(argv: list) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Agent O ops tools (stdlib only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("log", help="append an incident to Agent O's log")
    lg.add_argument("--agent", required=True, help="agent letter: W J P B O")
    lg.add_argument("--workflow", required=True, help="workflow name")
    lg.add_argument("--reason", default="", help="scrubbed log signature")
    lg.add_argument("--run-url", default="", help="Actions run URL")
    args = ap.parse_args(argv)
    if args.cmd == "log":
        rec = log_incident(args.agent, args.workflow, args.reason, args.run_url)
        print(f"incident logged for Agent O ({rec['agent']}, {rec['workflow']}) - "
              "the nightly morning meeting will diagnose it")
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
