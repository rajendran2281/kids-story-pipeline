"""Agent Q: the quality gate. Nothing low-quality survives this module.

Two layers:
1. Deterministic checks (fast, no model): length, dialogue share, banned words,
   franchise characters, cliche and AI-tell scan, repetitive-phrase scan.
2. Rubric critique + revision loop (model-based): the story is scored against
   the publishing rubric; if it is below the configured gate, the editor model
   rewrites it, and the result is only accepted if it actually improves.
"""
import logging
import re
import statistics

from . import compliance, prompts, storage

log = logging.getLogger("qa")

CLICHES = [
    "little did (he|she|they|it) know", "in the blink of an eye",
    "suddenly, (everything )?changed", "little did (anyone|he|she)",
    "once upon a time", "all's well that ends well", "heart skipped a beat",
    "time stood still", "breath (he|she) didn't know", "let out a breath",
    "one fateful day", "a journey of a thousand miles",
    "from that day (on|forward)", "and they all lived happily",
]
MORALIZING = [
    r"moral of the story", r"(learned|learnt) (a|an|their) (important|valuable|big) lesson",
    r"teaches us", r"the lesson (he|she|they) (learned|learnt)",
    r"(he|she|they) (learned|learnt) that (being|honesty|sharing|kindness)",
    r"from that day on,? (he|she|they) always",
]

AI_TELLS = [
    # LLM-isms and purple-prose tells
    r"testament to", r"tapestry of", r"symphony of", r"beacon of",
    r"little did", r"not only .{0,30} but also", r"it.{0,5}is worth noting",
    r"meticulous(ly)?", r"delve into", r"in conclusion",
    r"eyes (sparkled|twinkled) with", r"a (single )?tear rolled down",
    # stock emotional beats LLMs reach for constantly
    r"couldn't help but", r"couldn.t help but", r"heart (raced|pounded|hammered)",
    r"breath (he|she|they) didn't know (he|she|they) (was|were) holding",
    r"shivers? down (his|her|their) spine", r"a shiver ran down",
    r"(his|her|their) eyes widened", r"something (in|within) (him|her|them) shifted",
    r"let out a breath", r"released a breath (he|she) didn't",
    r"(he|she|they) felt a (surge|wave|pang) of",
    r"in that moment,? (he|she|they)",
    # stock beats measured in real 8B-model output (first production story)
    r"barely above a whisper", r"eyes lit up", r"mind (was )?racing",
    r"mind reeling", r"exchanged uneasy glances", r"jaws dropped",
    r"stomach (drop|dropped|sank)", r"heart skipped a beat",
    # structural AI symmetry habits
    r"no longer .{0,20},? but", r"not just .{0,30},? but .{0,30} too",
    r"little by little", r"step by step", r"one thing was (clear|certain)",
]

FILLERS = [r"\bvery\b", r"\breally\b", r"\bjust\b", r"\bsuddenly\b",
           r"\bactually\b", r"\bquite\b", r"\bsomehow\b"]

# Titles: the book's #1 sales tool. Generic or sloppy titles are blocked.
GENERIC_TITLES = [
    r"^(the )?(big |great |amazing |exciting |incredible |wonderful )?adventures?($| of)",
    r"^my (new )?(life|story|diary|best friend|first day)",
    r"^a story about", r"^the (story|tale) of (a|my)",
    r"^(the )?(moral|lesson)s?($| of| i | we )", r"what (i|we) learned",
    r"^untitled", r"^(book|story) (one|two|three|\d+)$",
    r"^(the )?(new )?(kid|girl|boy) (at|in) (school|town)$",
]
TITLE_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def title_gates(title: str, cfg: dict, ref=None) -> list[dict]:
    """Deterministic gates for the book title: attractive, specific, suitable,
    original. A failing title is regenerated before the story is written."""
    raw = (title or "").strip().strip('"\'').strip()
    words = re.findall(r"[\w'-]+", raw)
    # NOTE: gate details are logged in the PUBLIC Actions log of a public
    # repo, so they must never quote the proposed title itself (KDP
    # web-safety: the title is sealed inside the encrypted story file).
    checks = [
        compliance._("title length (3-8 words)", 3 <= len(words) <= 8,
                     f"proposed title has {len(words)} words"),
    ]
    generic = [p for p in GENERIC_TITLES if re.search(p, raw, re.I)]
    checks.append(compliance._("title is specific, not generic",
                               not generic,
                               "clean" if not generic else f"generic pattern: {generic}"))
    fr = compliance.FRANCHISE.search(raw)
    checks.append(compliance._("title originality (no franchise names)",
                               not fr,
                               "clean" if not fr else "contains a franchise name"))
    shouty = bool(TITLE_EMOJI.search(raw)) or raw.isupper() or raw == raw.lower()
    checks.append(compliance._(
        "title formatting (no emoji, proper capitalisation, no !!! clutter)",
        not shouty and not re.search(r"[!?]{2,}", raw),
        "clean" if not shouty else "emoji, ALL CAPS, all lowercase or !!! clutter"))
    past = storage.recent_themes(cfg["paths"]["stories"], days=365, ref=ref)
    dup = any(p.get("title", "").strip().lower() == raw.lower() for p in past)
    checks.append(compliance._("title not reused from the archive",
                               not dup,
                               "clean" if not dup else
                               f"'{raw}' was already used by an earlier story"))
    return checks


def deterministic_checks(text: str, cfg: dict) -> list[dict]:
    """Structural and safety gates that must all pass. Returns check results."""
    min_words = cfg["story"]["min_words"]
    wc = storage.word_count(text)
    share = storage.dialogue_share(text)

    checks = [
        compliance._("length", wc >= min_words,
                     f"{wc} words (need {min_words}+)"),
        compliance._("dialogue share", share >= cfg["story"]["dialogue_share_min"],
                     f"{share:.0%} dialogue paragraphs (need "
                     f"{cfg['story']['dialogue_share_min']:.0%}+)"),
    ]
    banned = [p.pattern for p in compliance.BANNED_PATTERNS if p.search(text)]
    checks.append(compliance._("age safety", not banned,
                               "clean" if not banned else f"hit: {banned}"))
    fr = compliance.FRANCHISE.search(text)
    checks.append(compliance._("originality", not fr,
                               "clean" if not fr else "contains a franchise name"))
    cliche_hits = [c for c in CLICHES if re.search(c, text, re.I)]
    checks.append(compliance._("cliche scan", len(cliche_hits) == 0,
                               "clean" if not cliche_hits else f"cliches: {cliche_hits}"))
    tell_hits = [t for t in AI_TELLS if re.search(t, text, re.I)]
    checks.append(compliance._("prose authenticity (no AI tells)", len(tell_hits) <= 1,
                               "clean" if len(tell_hits) <= 1 else
                               f"AI-tell phrases: {tell_hits}"))
    words_all = re.findall(r"\b\w+\b", text.lower())
    ly_adverbs = [w for w in words_all if w.endswith("ly") and len(w) > 4]
    checks.append(compliance._(
        "adverb economy (show, don't modify)",
        len(ly_adverbs) / max(1, len(words_all)) <= 0.025,
        f"{len(ly_adverbs)} -ly adverbs per {len(words_all)} words "
        f"({len(ly_adverbs) / max(1, len(words_all)):.1%}, ceiling 2.5%)"))
    filler_count = sum(len(re.findall(f, text, re.I)) for f in FILLERS)
    checks.append(compliance._(
        "filler economy",
        filler_count / max(1, len(words_all)) <= 0.010,
        f"{filler_count} filler words ({filler_count / max(1, len(words_all)):.2%}, "
        f"ceiling 1.0%)"))
    sent_lens = [len(re.findall(r"\w+", x))
                 for x in re.split(r"[.!?]+\s*", text) if x.strip()]
    if len(sent_lens) >= 10:
        burst = statistics.pstdev(sent_lens)
        checks.append(compliance._(
            "human rhythm (sentence-length burstiness)",
            burst >= 3.0,
            f"variation {burst:.1f} words (floor 3.0) - human prose is "
            f"uneven; uniform sentences read machine-made"))
    checks.append(compliance._("repetition", not _repetitive(text),
                               "clean" if not _repetitive(text) else
                               "same 5+ word phrase used 3+ times"))

    # --- reader psychology checks (9-12 reading habits) ---
    sentences = [x for x in re.split(r"[.!?]+\s*", text) if x.strip()]
    lengths = [len(re.findall(r"\w+", x)) for x in sentences]
    if lengths:
        avg = sum(lengths) / len(lengths)
        longest = max(lengths)
        short_share = sum(1 for L in lengths if L <= 8) / len(lengths)
        checks.append(compliance._(
            "sentence rhythm (10-15 min reading sessions)",
            avg <= 22 and longest <= 40 and short_share >= 0.10,
            f"avg {avg:.1f} words, longest {longest}, "
            f"{short_share:.0%} punchy short sentences"))
    grade = flesch_kincaid(text)
    checks.append(compliance._(
        "readability for 9-12 (Flesch-Kincaid ceiling)",
        grade <= 9.5,
        f"grade {grade:.1f} (ceiling 9.5)" + (" - note: simple text, consider richer vocabulary" if grade < 4 else "")))
    moral = [m for m in MORALIZING if re.search(m, text, re.I)]
    checks.append(compliance._(
        "no moralizing (kids resent stated lessons)",
        not moral, "clean" if not moral else f"stated lessons: {moral}"))
    parts = [x for x in re.split(r"\n\s*\*\s\*\s\*\s*\n", text) if x.strip()]
    sizes = [storage.word_count(x) for x in parts] or [0]
    checks.append(compliance._(
        "chapter pacing (finishable in one sitting)",
        all(250 <= n <= 1500 for n in sizes),
        f"sections: {sizes} words each (band 250-1500)"))
    return checks


def flesch_kincaid(text: str) -> float:
    """Flesch-Kincaid grade estimate (standard syllable heuristic)."""
    sentences = [x for x in re.split(r"[.!?]+\s*", text) if x.strip()]
    words = re.findall(r"[A-Za-z]+", text)
    if not sentences or not words:
        return 0.0

    def syllables(w: str) -> int:
        w = w.lower()
        groups = re.findall(r"[aeiouy]+", w)
        n = len(groups)
        if n <= 0:
            n = 1
        if w.endswith("e") and n > 1 and not w.endswith(("le", "ee", "ye")):
            n -= 1
        return max(1, n)

    syllables_total = sum(syllables(w) for w in words)
    asl = len(words) / len(sentences)
    asw = syllables_total / len(words)
    return 0.39 * asl + 11.8 * asw - 15.59


def _repetitive(text: str) -> bool:
    """Flag any 5-word phrase used 3+ times (a filler symptom of weak models).
    N-grams are measured within sentences only, so normal dialogue
    alternation across paragraphs is not counted."""
    counts: dict[str, int] = {}
    for para in text.split("\n"):
        for sentence in re.split(r"[.!?]+\s*", para):
            words = re.findall(r"\w+", sentence.lower())
            for i in range(len(words) - 4):
                g = " ".join(words[i:i + 5])
                counts[g] = counts.get(g, 0) + 1
                if counts[g] >= 3:
                    return True
    return False


def tell_matches(text: str) -> list[str]:
    """Actual stock-phrase snippets found in the text (for prompt feedback)."""
    hits = []
    for pat in AI_TELLS + CLICHES + MORALIZING:
        for m in re.finditer(pat, text, re.I):
            snippet = m.group(0).strip()
            if snippet.lower() not in [h.lower() for h in hits]:
                hits.append(snippet)
    return hits


def _repeated_ngrams(text: str) -> dict[str, int]:
    """5-word phrases that appear 3+ times (the repetition check's target)."""
    words = re.findall(r"\b\w+\b", text.lower())
    grams = [" ".join(words[i:i + 5]) for i in range(len(words) - 4)]
    return {g: c for g, c in
            ((g, grams.count(g)) for g in set(grams)) if c >= 3}


def flagged_sentences(text: str, cfg: dict, cap: int = 20) -> list[tuple[int, str]]:
    """Sentences carrying stock AI phrasing or 3x-repeated 5-grams, as
    (character offset, sentence) pairs, at most `cap` of them."""
    repeated = set(_repeated_ngrams(text))
    flagged = []
    for m in re.finditer(r"[^.!?\n]+[.!?]*", text):
        raw = m.group(0)
        s = raw.strip()
        if not s:
            continue
        low = s.lower()
        hit = any(re.search(p, s, re.I) for p in AI_TELLS + CLICHES + MORALIZING)
        hit = hit or any(g in low for g in repeated)
        if hit:
            lead = len(raw) - len(raw.lstrip())
            flagged.append((m.start() + lead, s))
    # keep the most tell-dense sentences when over the cap
    if len(flagged) > cap:
        def _density(pair):
            return sum(1 for p in AI_TELLS + CLICHES + MORALIZING
                       if re.search(p, pair[1], re.I))
        flagged.sort(key=_density, reverse=True)
        flagged = flagged[:cap]
        flagged.sort()  # document order
    return flagged


def surgical_revision(llm, cfg: dict, text: str) -> tuple[str, int]:
    """Cheap sentence-level repair: rewrite ONLY the flagged sentences in one
    small LLM call instead of a 60-minute full-story rewrite. Returns
    (text, number of sentences replaced). Keeps the original when the repair
    does not reduce the flag count (never makes things worse)."""
    flagged = flagged_sentences(text, cfg)
    if not flagged:
        return text, 0
    items = "\n".join(f"{i}: {s}" for i, (off, s) in enumerate(flagged, 1))
    log.info("surgical revision: %d flagged sentences", len(flagged))
    try:
        out = llm.json_chat(prompts.EDITOR_SYSTEM, prompts.SURGICAL_USER.format(
            items=items))
    except Exception as exc:  # noqa: BLE001 - a failed repair must not kill the run
        log.warning("surgical revision call failed (%s) - keeping original",
                    type(exc).__name__)
        return text, 0
    rewrites = {int(r.get("id")): (r.get("text") or "").strip()
                for r in (out.get("rewrites") or [])
                if isinstance(r, dict) and r.get("id") is not None}
    original = text
    n_tells_before = len(tell_matches(text))
    fixed = 0
    for i, (off, sent) in sorted(enumerate(flagged, 1), key=lambda x: x[1][0],
                                 reverse=True):
        new = rewrites.get(i)
        if new and new.lower() != sent.lower() and storage.word_count(new) >= 3:
            assert text[off:off + len(sent)].lower() == sent.lower()
            text = text[:off] + new + text[off + len(sent):]
            fixed += 1
    if not fixed:
        log.info("surgical revision: model returned no usable rewrites")
        return original, 0
    # accept only if the stock-phrase count actually dropped
    if len(tell_matches(text)) >= n_tells_before:
        log.info("surgical revision did not help - keeping original prose")
        return original, 0
    log.info("surgical revision: %d/%d sentences rewritten", fixed, len(flagged))
    return text, fixed


def critique(llm, metadata: dict, text: str) -> dict:
    """Rubric score via the judge prompts. Returns the score dict."""
    result = llm.json_chat(prompts.JUDGE_SYSTEM, prompts.JUDGE_USER.format(
        metadata=_meta_line(metadata), story=text))
    scores = result.get("scores") or {}
    total = sum(max(1, min(10, int(v))) for v in scores.values()
                if v is not None) or int(result.get("total") or 0)
    return {"scores": scores, "total": total,
            "verdict": result.get("one_line_verdict", "")}


def revise_loop(llm, cfg: dict, metadata: dict, text: str) -> tuple[str, dict]:
    """Score the story against the publishing rubric; if below the configured
    gate, revise with the editor model. Revisions are kept only if they improve
    the score without breaking the deterministic checks."""
    gate = cfg["quality"]["story_gate"]
    max_revisions = cfg["quality"]["max_revisions"]
    # cheap sentence surgery FIRST: fixes stock phrasing without the
    # 60-minute full-story rewrite that used to blow the runner timeout
    text, fixed = surgical_revision(llm, cfg, text)
    if fixed:
        log.info("quality gate: %d sentences repaired surgically", fixed)
    best = critique(llm, metadata, text)
    log.info("quality score: %s/100 (gate %s)", best["total"], gate)
    revisions = 0
    while best["total"] < gate and revisions < max_revisions:
        revisions += 1
        weak = [k for k, v in (best["scores"] or {}).items()
                if isinstance(v, int) and v <= 7] or ["overall polish"]
        log.info("revision %d/%d - weak: %s", revisions, max_revisions, weak)
        rewritten = llm.chat(prompts.EDITOR_SYSTEM, prompts.EDITOR_REVISE_USER.format(
            total=best["total"], weak=", ".join(weak), verdict=best["verdict"],
            story=text, min_words=cfg["story"]["min_words"]))
        new_score = critique(llm, metadata, rewritten)
        det_ok = all(c["pass"] for c in deterministic_checks(rewritten, cfg))
        if new_score["total"] > best["total"] and det_ok:
            log.info("revision accepted: %s -> %s", best["total"], new_score["total"])
            text, best = rewritten, new_score
        else:
            log.info("revision rejected (score %s, structural ok: %s)",
                      new_score["total"], det_ok)
            break
    return text, best


def _meta_line(meta: dict) -> str:
    keys = ["title", "date", "theme", "contemporary hook", "one-line pitch"]
    return "; ".join(f"{k}: {meta[k]}" for k in keys if k in meta)
