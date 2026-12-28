"""Agent W: daily researcher & writer. Researches trends, then writes one original
2000+ word middle-grade story chapter by chapter (local models write better this way),
verifies the word count, and saves it to the archive."""
import datetime as _dt
import logging

from . import prompts, qa, quality, search, storage

log = logging.getLogger("writer")


def _good_title(llm, title: str, cfg: dict, date) -> str:
    """Title gate: a generic or sloppy title is rejected and regenerated (max 3
    tries). The title is the book's #1 sales tool, so it must be attractive,
    specific and suitable for 9-12 readers before any chapter is written."""
    system = prompts.WRITER_SYSTEM.format(audience=cfg["story"]["audience"],
                                          language=cfg["story"]["language"])
    for _ in range(3):
        gates = qa.title_gates(title, cfg, ref=date)
        if all(g["pass"] for g in gates):
            return title
        problems = "; ".join(f"{g['check']} ({g['detail']})"
                             for g in gates if not g["pass"])
        log.info("title gate rejected the proposed title: %s", problems)
        title = llm.chat(system, prompts.TITLE_FIX_USER.format(
            bad_title=title, problems=problems)).strip().strip('"\'').strip()
    log.warning("keeping best-attempt title after 3 tries")
    return title


def write_story(llm, researcher: search.Researcher, cfg: dict, date: _dt.date,
                force: bool = False) -> dict:
    paths = cfg["paths"]
    min_words = cfg["story"]["min_words"]
    chapters_n = cfg["story"]["chapters"]
    target = cfg["story"]["chapter_target_words"]

    existing = paths["stories"] / f"story-{date.isoformat()}.md"
    if existing.exists() and not force:
        return {"skipped": f"story for {date} already exists: {existing.name}"}

    # 1) Research current trends (skipped in offline/test mode)
    research_block = "(no research available: running offline)"
    if researcher is not None:
        log.info("researching current trends for 9-12 audience")
        research_block = search.format_research(researcher.research_hooks())

    # 2) Avoid repeating recent themes
    recent = storage.recent_themes(paths["stories"], days=10, ref=date)
    recent_block = "\n".join(
        f"- {t['date']}: '{t['title']}' (theme: {t['theme']}; hook: {t['hook']})"
        for t in recent) or "(no previous stories yet)"

    # 3) Outline (with last week's editorial focus if Agent O ran a post-mortem)
    focus = quality.focus_text()
    if focus:
        log.info("applying editorial focus from the quality post-mortem")
    log.info("asking %s for a story outline", llm.model)
    outline_user = prompts.OUTLINE_USER.format(
        date=date.isoformat(), recent=recent_block, research=research_block,
        chapters=chapters_n, audience=cfg["story"]["audience"])
    if focus:
        outline_user += ("\n\nEDITORIAL FOCUS from last week's quality review "
                         "(follow strictly):\n" + focus)
    outline = llm.json_chat(
        prompts.WRITER_SYSTEM.format(audience=cfg["story"]["audience"],
                                     language=cfg["story"]["language"]),
        outline_user)
    outline["title"] = _good_title(
        llm, (outline.get("title") or "").strip(), cfg, date)
    outline["chapters"] = outline.get("chapters", [])[:chapters_n]
    while len(outline["chapters"]) < chapters_n:  # model gave too few chapters
        outline["chapters"].append({
            "number": len(outline["chapters"]) + 1, "title": "Turning Point",
            "summary": "The protagonist takes a decisive step toward their goal.",
            "ending_beat": "..."})
    character = outline.get("protagonist", {})

    # 4) Write chapters one by one, continuing from each previous beat.
    #    A rolling ban list feeds every stock phrase detected so far back
    #    into the next chapter prompt, so the model cannot keep reaching
    #    for the same "eyes sparkled / heart pounded" beats chapter after
    #    chapter (the root cause of the structural warnings).
    chapter_texts, total = [], 0
    prev_ending = "(this is the first chapter)"
    banned: list[str] = []
    for i, ch in enumerate(outline["chapters"], start=1):
        log.info("writing chapter %d/%d", i, len(outline["chapters"]))
        text = llm.chat(
            prompts.WRITER_SYSTEM.format(audience=cfg["story"]["audience"],
                                         language=cfg["story"]["language"]),
            prompts.CHAPTER_USER.format(
                outline=_json_compact(outline), character=_json_compact(character),
                number=i, total=len(outline["chapters"]), chapter_title=ch.get("title", ""),
                chapter_summary=ch.get("summary", ""), prev_ending=prev_ending,
                target_words=target, language=cfg["story"]["language"],
                banned="\n".join(f"- \"{b}\"" for b in banned) or "(none yet)"),
            temperature=0.85)
        if storage.word_count(text) < target - 120:  # expand short chapters once
            log.info("chapter %d short, expanding", i)
            text = llm.chat(
                prompts.WRITER_SYSTEM.format(audience=cfg["story"]["audience"],
                                             language=cfg["story"]["language"]),
                prompts.EXPAND_USER.format(outline=_json_compact(outline), number=i,
                                          chapter_title=ch.get("title", ""), target_words=target),
                temperature=0.8)
        new_banned = [m for m in qa.tell_matches(text)
                      if m.lower() not in [b.lower() for b in banned]]
        if new_banned:
            banned.extend(new_banned[:6])
            banned = banned[-15:]     # keep the prompt compact
            log.info("chapter %d: %d stock phrase(s) banned from later chapters",
                     i, len(new_banned))
        chapter_texts.append(text)
        total += storage.word_count(text)
        prev_ending = text.strip().splitlines()[-1]

    # 5) Assemble + verify length
    story = "\n\n* * *\n\n".join(chapter_texts)
    attempts = 0
    while storage.word_count(story) < min_words and attempts < 2:
        log.info("story below %d words (%d), writing an extra scene", min_words, total)
        extra = llm.chat(
            prompts.WRITER_SYSTEM.format(audience=cfg["story"]["audience"],
                                         language=cfg["story"]["language"]),
            prompts.CHAPTER_USER.format(
                outline=_json_compact(outline), character=_json_compact(character),
                number=len(outline["chapters"]) + 1 + attempts,
                total=len(outline["chapters"]) + 1 + attempts,
                chapter_title="One More Scene",
                chapter_summary="An extra scene that deepens the emotional core just before "
                                "the resolution, consistent with everything written so far.",
                prev_ending=prev_ending, target_words=target,
                language=cfg["story"]["language"],
                banned="\n".join(f"- \"{b}\"" for b in banned) or "(none yet)"),
            temperature=0.85)
        story += "\n\n* * *\n\n" + extra
        prev_ending = extra.strip().splitlines()[-1]
        total = storage.word_count(story)
        attempts += 1

    # 6) Quality gate: deterministic checks + rubric critique + editor revisions.
    #    A story that still fails structural checks is quarantined so the judge
    #    will never shortlist it for publication.
    det = qa.deterministic_checks(story, cfg)
    failed = [c for c in det if not c["pass"]]
    if failed:
        # check NAMES only in the public Actions log; details stay private
        log.warning("structural issues: %s - requesting editor revision",
                     [c["check"] for c in failed])
    story, scorecard = qa.revise_loop(llm, cfg,
                                      {"title": outline.get("title", ""),
                                       "theme": outline.get("theme", ""),
                                       "contemporary hook": outline.get("contemporary_hook", "")},
                                      story)
    det = qa.deterministic_checks(story, cfg)
    failed = [c["check"] for c in det if not c["pass"]]
    quarantine = failed or scorecard["total"] < cfg["quality"]["story_gate"]
    log.info("final quality: %s/100, structural %s", scorecard["total"],
             "FAIL" if failed else "PASS")

    # 7) Save with metadata block
    wc = storage.word_count(story)
    metadata = {
        "Title": outline.get("title", "Untitled"),
        "Date": date.isoformat(),
        "Theme": outline.get("theme", ""),
        "Contemporary hook": outline.get("contemporary_hook", ""),
        "Word count": f"{wc} (verified)",
        "Reading age": "9-12",
        "One-line pitch": outline.get("one_line_pitch", ""),
        "Quality score": f"{scorecard['total']}/100",
        "Quality flags": ", ".join(failed) if failed else "none",
        "Publishable": "no (quarantined)" if quarantine else "yes",
        "AI-generated content": "yes - disclose to Amazon KDP at upload",
        "Outline": _json_compact({"protagonist": character,
                                  "chapters": outline["chapters"]}),
    }
    path = storage.save_story(paths["stories"], date, metadata, story)
    log.info("saved %s (%d words, dialogue share %.0f%%)", path.name, wc,
             storage.dialogue_share(story) * 100)
    return {"file": path.name, "title": metadata["Title"], "words": wc,
            "theme": metadata["Theme"], "hook": metadata["Contemporary hook"],
            "pitch": metadata["One-line pitch"],
            "quality": scorecard["total"], "publishable": not quarantine,
            "flags": failed,
            "dialogue_share": round(storage.dialogue_share(story), 2)}


def _json_compact(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=1)
