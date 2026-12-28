"""Agent J: weekly judge. Scores Monday-Friday stories on the 10-criterion rubric,
picks the winner, saves a winner-YYYY-WW.md record with polish notes."""
import datetime as _dt
import logging

from . import prompts, quality, storage

log = logging.getLogger("judge")

CRITERIA = ["emotional_resonance", "dialogue_quality", "plot_pacing", "protagonist_agency",
            "originality", "contemporary_hook", "prose_quality", "age_fit_safety",
            "length_craft", "illustration_potential"]


def judge_week(llm, cfg: dict, ref: _dt.date, min_stories: int = 2) -> dict:
    paths = cfg["paths"]
    stories = storage.week_stories(paths["stories"], ref)
    if len(stories) < min_stories:
        return {"skipped": f"only {len(stories)} stories this week (need {min_stories})"}

    # 1) Score each story
    scored = []
    for p in stories:
        s = storage.parse_story(p)
        if s["metadata"].get("publishable", "yes").startswith("no"):
            log.info("skipping quarantined story %s", p.name)
            continue
        wc = storage.word_count(s["body"])
        share = round(storage.dialogue_share(s["body"]), 2)
        log.info("scoring %s (%d words, dialogue %.0f%%)", p.name, wc, share * 100)
        result = llm.json_chat(prompts.JUDGE_SYSTEM, prompts.JUDGE_USER.format(
            metadata=_meta_line(s["metadata"]) + f"; measured word count: {wc}; "
                     f"measured dialogue paragraph share: {share:.0%}",
            story=s["body"]))
        result["file"] = p.name
        result["date"] = s["metadata"].get("date", storage.STORY_RE.match(p.name).group(1))
        result["title"] = s["metadata"].get("title", p.stem)
        result["measured_words"] = wc
        result["scores"] = {k: max(1, min(10, int(v)))
                            for k, v in (result.get("scores") or {}).items()
                            if k in CRITERIA}
        result["total"] = sum(result["scores"].values()) or result.get("total", 0)
        scored.append(result)

    if not scored:
        quality.save_scorecard(ref, [], None, cfg["quality"]["winner_gate"],
                                quarantined=len(stories))
        return {"skipped": "all of this week's stories are quarantined; "
                           "no winner, no book this week"}

    # 2) Pick the winner (deterministic tie-breaks in code, not in the model).
    #    Publication bar: only stories at or above the winner gate are eligible.
    #    If nothing reaches the bar, NO winner is declared this week.
    gate = cfg["quality"]["winner_gate"]
    eligible = [r for r in scored if r["total"] >= gate]
    if not eligible:
        # v1.33: save the week's numbers so Agent O can run the root-cause
        # post-mortem and teach the writer for the coming week.
        quality.save_scorecard(ref, scored, None, gate,
                                quarantined=len(stories) - len(scored))
        msg = (f"no story reached the publication bar this week "
               f"(best {max(r['total'] for r in scored)}/100, gate {gate}/100). "
               f"No book will be produced.")
        log.warning(msg)
        return {"skipped": msg}
    best = sorted(eligible, key=lambda r: (
        r["total"],
        r["scores"].get("emotional_resonance", 0),
        r["scores"].get("dialogue_quality", 0),
        r["scores"].get("originality", 0)))[-1]

    # 3) Justification + polish notes from the judge model
    summaries = "\n".join(
        f"- story-{r['date']}: total {r['total']}/100 — "
        f"{r.get('one_line_verdict', '')}" for r in scored)
    pick = llm.json_chat(prompts.JUDGE_SYSTEM, prompts.JUDGE_PICK_USER.format(
        score_summaries=summaries))

    # 4) Save the weekly record
    lines = [f"# Weekly Winner {ref.isocalendar()[0]} Week {ref.isocalendar()[1]:02d}", "",
             f"Week: {ref - _dt.timedelta(days=ref.weekday())} to "
             f"{ref - _dt.timedelta(days=ref.weekday() - 4)}", "",
             "## Scores", "",
             "| Story | Total | Emotional | Dialogue | Plot | Agency | Original | Hook | "
             "Prose | Age fit | Craft | Art |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in sorted(scored, key=lambda x: -x["total"]):
        sc = r["scores"]
        lines.append(
            f"| story-{r['date']} | {r['total']} | "
            f"{sc.get('emotional_resonance', '-')} | {sc.get('dialogue_quality', '-')} | "
            f"{sc.get('plot_pacing', '-')} | {sc.get('protagonist_agency', '-')} | "
            f"{sc.get('originality', '-')} | {sc.get('contemporary_hook', '-')} | "
            f"{sc.get('prose_quality', '-')} | {sc.get('age_fit_safety', '-')} | "
            f"{sc.get('length_craft', '-')} | {sc.get('illustration_potential', '-')} |")
    lines += ["", f"## Winner", "",
              f"**Winner: story-{best['date']}**", "",
              pick.get("justification", ""), "", "## Polish notes for Agent P", ""]
    for note in pick.get("polish_notes", []):
        lines.append(f"- {note}")
    record = "\n".join(lines) + "\n"
    path = storage.save_winner(paths["winners"], ref, record)
    log.info("winner saved to %s", path.name)
    quality.save_scorecard(ref, scored, f"story-{best['date']}", gate,
                           quarantined=len(stories) - len(scored))
    return {"winner": f"story-{best['date']}", "title": best["title"],
            "total": best["total"], "record": path.name, "scores": scored,
            "justification": pick.get("justification", ""),
            "polish_notes": pick.get("polish_notes", [])}


def _meta_line(meta: dict) -> str:
    keys = ["title", "date", "theme", "contemporary hook", "one-line pitch"]
    return "; ".join(f"{k}: {meta[k]}" for k in keys if k in meta)
