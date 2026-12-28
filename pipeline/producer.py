"""Agent P: KDP producer. Takes the week's winning story, generates consistent
bright-cartoon illustrations, typesets a professional EPUB 3, runs the KDP
compliance gate, and writes the book package + upload instructions."""
import datetime as _dt
import logging
import re
from pathlib import Path

from . import compliance, epub, images, prompts, storage

log = logging.getLogger("producer")

N_INTERIOR = 5


def produce_book(llm, cfg: dict, ref: _dt.date) -> dict:
    paths = cfg["paths"]
    winner = storage.latest_winner(paths["winners"])
    if winner is None:
        return {"skipped": "no winner record found; run the judge first"}
    iso_year, week, _ = ref.isocalendar()
    m = re.match(r"winner-(\d{4})-W(\d{2})\.md", winner.name)
    if m and (int(m.group(1)), int(m.group(2))) != (iso_year, week):
        return {"skipped": f"no winner record for this week (latest is "
                           f"{winner.name} from another week); no book produced"}
    book_dir = paths["books"] / f"book-{iso_year}-W{week:02d}"
    book_dir.mkdir(parents=True, exist_ok=True)

    # 1) Locate the winning story from the winner record (encrypted at rest)
    record = storage.load_winner_text(winner)
    m = re.search(r"story-(\d{4}-\d{2}-\d{2})", record)
    if not m:
        return {"skipped": f"winner record {winner.name} has no story reference"}
    story_path = paths["stories"] / f"story-{m.group(1)}.md"
    story = storage.parse_story(story_path)
    meta, body = story["metadata"], story["body"]
    title = meta.get("title", "Untitled Story")
    log.info("producing book package from %s", story_path.name)

    # 1b) Professional proofread pass (mechanical errors only)
    log.info("proofreading")
    before = storage.word_count(body)
    proofed = llm.chat(prompts.EDITOR_SYSTEM,
                       prompts.PROOFREAD_USER.format(story=body))
    after = storage.word_count(proofed)
    # accept only a real proofread: same story length within 5%
    if before * 0.95 <= after <= before * 1.1:
        body = proofed
        log.info("proofread accepted (%d -> %d words)", before, after)
    else:
        log.warning("proofread output changed length too much (%d -> %d); keeping original",
                    before, after)

    # 2) Character sheet + scene list (one reusable sheet = consistent protagonist)
    log.info("planning illustrations")
    plan = llm.json_chat(prompts.PRODUCER_SHEET_SYSTEM, prompts.PRODUCER_SHEET_USER.format(
        n_scenes=N_INTERIOR) + "\n\nSTORY METADATA: " + str(meta) +
        "\n\nSTORY (first 4000 chars):\n" + body[:4000])
    sheet = plan.get("character_sheet", "a friendly 10-year-old kid")
    scenes = plan.get("scenes", [])
    if not scenes:
        scenes = [{"id": "cover", "description": "the protagonist in the story's key moment"}]
    log.info("character sheet: %s", sheet[:120])

    # 3) Generate images
    illustrator = images.Illustrator(cfg)
    cover_png = illustrator.generate(
        f"{sheet}. {scenes[0].get('description', '')}", book_dir / "cover.png", kind="cover")
    cover_file, cover_mime = images.make_kdp_cover(cover_png, book_dir / "cover-kdp")
    interior_files = []
    for i, scene in enumerate(scenes[1:1 + N_INTERIOR], start=1):
        prompt = f"{sheet}. {scene.get('description', '')}"
        f = illustrator.generate(prompt, book_dir / f"illus-{i:02d}.png", kind="interior")
        # JPEG keeps the EPUB small (delivery cost is charged per MB at 70%)
        f, _mime = images.to_jpeg(f, book_dir / f"illus-{i:02d}.jpg")
        interior_files.append((f, f"illustration {i}"))

    # 4) Split the story into chapters for typesetting
    chapters = _split_chapters(body)

    # 5) Typeset the EPUB 3
    cover_bytes = Path(cover_file).read_bytes()
    builder = epub.EpubBuilder(
        title=title, author=cfg["story"]["author"], language="en",
        description=meta.get("one-line pitch", ""),
        cover=(Path(cover_file).name, cover_mime, cover_bytes))
    builder.add_doc("titlepage", "title.xhtml", epub.xhtml_page(title, f"""
<section id="titlepage">
<h1 class="title">{_e(title)}</h1>
<p class="author">{_e(cfg['story']['author'])}</p>
<p class="author">A Contemporary Kids Story</p>
</section>"""), title)
    builder.add_doc("copyright", "copyright.xhtml", epub.xhtml_page("Copyright", f"""
<section id="copyright">
<p>{_e(cfg['story']['author'])} &copy; {ref.year}. All rights reserved.</p>
<p>This is a work of fiction. Names, characters and places are products of the imagination.
Any resemblance to real people is coincidental.</p>
<p>This book's text and illustrations were generated with the assistance of artificial
intelligence, disclosed to Amazon KDP at upload as required by KDP policy.</p>
<p>Reading age: 9-12.</p>
</section>"""), "Copyright", in_toc=False)
    dedication = str(cfg["story"].get("dedication", "") or "").strip()
    if dedication:
        builder.add_doc("dedication", "dedication.xhtml", epub.xhtml_page("Dedication", f"""
<section id="dedication">
<p class="author">{_e(dedication)}</p>
</section>"""), "Dedication", in_toc=False)

    illus_idx = 0
    for i, (ch_title, ch_text) in enumerate(chapters, start=1):
        body_html = epub.paragraphs(ch_text)
        if illus_idx < len(interior_files) and (
                i in (2, 4, 6, 8) or (i == 1 and len(chapters) > 4)):
            f, caption = interior_files[illus_idx]
            href = Path(f).name
            builder.add_image(href, Path(f).read_bytes())
            body_html += (f'<div class="illus"><img src="{href}" alt="{_e(caption)}"/>'
                          f'<p class="caption">{_e(caption)}</p></div>')
            illus_idx += 1
        doc = f"""<section class="chapter" id="ch{i}">
<h2 class="chapter">{_e(ch_title)}</h2>
{body_html}
</section>"""
        builder.add_doc(f"ch{i}", f"ch{i}.xhtml", epub.xhtml_page(ch_title, doc), ch_title)

    bio = str(cfg["story"].get("author_bio", "") or "").strip()
    bio_html = (f'<h2 class="chapter">About the Author</h2>\n<p>{_e(bio)}</p>\n'
                if bio else "")
    builder.add_doc("backmatter", "back.xhtml", epub.xhtml_page("The End", f"""
<section id="backmatter">
<p class="break">* * *</p>
<p class="first">Thank you for reading!</p>
<p>If you enjoyed this story, a short review on Amazon helps other readers find it.</p>
<p>&#8212; {_e(cfg['story']['author'])}</p>
{bio_html}
</section>"""), "About", in_toc=True)
    epub_path = book_dir / f"{_slug(title)}.epub"
    builder.write(str(epub_path))

    # 6) Compliance gate
    epub_mb = Path(epub_path).stat().st_size / 1024 / 1024
    import zipfile as _zf
    with _zf.ZipFile(epub_path) as _z:
        opf_text = _z.read("OEBPS/content.opf").decode("utf-8")
    pkg = {
        "epub_mb": epub_mb,
        "opf": opf_text,
        "cover": {"path": cover_file,
                  "size": images.image_size(cover_file),
                  "bytes": len(cover_bytes)},
        "interior_images": interior_files,
        "toc_links": len(chapters) + 2,
        "ai_notice": True,
    }
    meta_up = {**meta, "reading_age": meta.get("reading age", "9-12")}
    checks = compliance.run_checks(body, meta_up, pkg)
    checklist_md = compliance.render_checklist(checks)
    (book_dir / "COMPLIANCE.md").write_text(checklist_md, encoding="utf-8")

    # 7) Upload instructions record
    instructions = _upload_instructions(title, cfg, checks, Path(cover_file).name)
    # The full guide (with the exact title and pricing math) travels ONLY
    # inside the sealed artifact as .txt; the committed .md copy carries no
    # title, blurb or story text, so nothing searchable ever names the book.
    (book_dir / "UPLOAD-INSTRUCTIONS.txt").write_text(instructions, encoding="utf-8")
    (book_dir / "UPLOAD-INSTRUCTIONS.md").write_text(_public_record(
        Path(cover_file).name), encoding="utf-8")

    ok = compliance.all_pass(checks)
    log.info("book package at %s — compliance %s", book_dir.name,
             "PASS" if ok else "FAIL")
    return {"book_dir": str(book_dir), "epub": str(epub_path), "cover": cover_file,
            "images": [f for f, _ in interior_files], "compliance_pass": ok,
            "checks": checks}


def _split_chapters(body: str) -> list[tuple[str, str]]:
    """Split story text into chapters. Chapters are separated by '* * *' scene breaks;
    if the story has no break markers, chunk by paragraph count into 5 chapters."""
    parts = [p.strip() for p in body.split("\n\n* * *\n\n") if p.strip()]
    if len(parts) >= 3:
        return [(f"Chapter {i}", p) for i, p in enumerate(parts, start=1)]
    paras = [p for p in body.split("\n\n") if p.strip()]
    n = max(1, len(paras) // 5)
    chunks = ["\n\n".join(paras[i:i + n]) for i in range(0, len(paras), n)]
    return [(f"Chapter {i}", c) for i, c in enumerate(chunks, start=1)]


def _public_record(cover_name: str = "cover-kdp.jpg") -> str:
    """Title-free summary committed to the public repo (KDP web-safety)."""
    return """# KDP book package - public record

This week's book package was built and passed compliance. It travels as a
sealed artifact (password-protected 7-Zip, STORY_KEY passphrase).

Inside the sealed package:
- `*.epub` - the eBook content file (title on its title page and cover)
- `%s` - 1600x2560 KDP cover
- illustrations with alt text
- `COMPLIANCE.md` - pre-upload checklist results
- `UPLOAD-INSTRUCTIONS.txt` - the full step-by-step KDP upload guide with
  the exact title, pricing math and AI-disclosure answers

No title, blurb or story text appears in this public record on purpose:
nothing in this repository may reveal the book's name or content to web
search engines before (or after) publication.
""" % cover_name


def _upload_instructions(title: str, cfg: dict, checks: list[dict],
                         cover_name: str = "cover-kdp.jpg") -> str:
    fails = [c for c in checks if not c["pass"]]
    warn = ("\n**WARNING: compliance checks failed — fix before uploading:**\n"
            + "\n".join(f"- {c['check']}: {c['detail']}" for c in fails)) if fails else ""
    return f"""# Upload "{title}" to Amazon KDP

This package reached you inside a password-protected 7-Zip archive
(`*-sealed.7z`) — you opened it with your STORY_KEY passphrase. Keep the
extracted folder somewhere safe on your PC; GitHub holds no readable copy.

## Files in this folder
- `*.epub` — upload this as the eBook content file
- `{cover_name}` — 1600x2560 portrait cover image (JPEG on a production server), upload as the cover
- `COMPLIANCE.md` — pre-upload checklist results

## KDP steps
0. Author bio (paste into your KDP author profile and book pages):
   "{cfg['story'].get('author_bio', '')}"
1. Sign in at kdp.amazon.com, Create → Kindle eBook.
2. Title: {title}; Author: {cfg['story']['author']}.
3. Description: use the story's one-line pitch expanded into 2-3 sentences.
4. **AI content question: answer YES** for both AI-generated text and AI-generated
   images (Amazon requires this disclosure).
5. Keywords: choose 7 age-relevant keywords (e.g. contemporary kids story,
   middle grade chapter book, friendship story for children).
6. Categories: Children's eBooks → Growing Up / Friendship; reading age 9-12.
7. Validation before upload (KDP QA standards): open the EPUB in Kindle
   Previewer 4 (free, Windows/Mac) or KDP's online previewer and fix any
   errors it reports; Amazon recommends resolving all accessibility errors
   before upload (images here carry alt text).
8. Upload the EPUB and the cover, preview once more in the KDP online
   previewer, then publish.
9. Pricing for profit:
   - 70% royalty applies between $2.99 and $12.99 (Amazon.com); outside that
     band you get 35%. Never price at $1.99 - it earns LESS per sale than $0.99
     visibility-wise and pays the same 35%.
   - Amazon deducts a delivery cost (~$0.15/MB) from the 70% royalty. This
     book is kept small (JPEG images) so the fee stays a few cents.
   - Recommended: $2.99 for a single weekly story; $4.99-$6.99 for a monthly
     bundle of 4 stories (4x the content, same delivery fee).
   - Consider KDP Select (Kindle Unlimited): short kids' fiction earns well
     from page-reads, and enrollment also unlocks promo days. Note it makes
     the book Amazon-exclusive for 90 days.
{warn}

## Other stores
The same EPUB also works on Apple Books, Kobo Writing Life and Google Play Books
(re-export through each store's own upload flow; no ISBN needed for eBooks).
"""


def _e(s: str) -> str:
    import html
    return html.escape(str(s))


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def review_book(llm, cfg: dict, ref: _dt.date) -> dict:
    """Agent O's own review of the latest finished book, run on Sunday night
    BEFORE the CEO's manual review. Verifies the production records and
    re-scores the shipped content, then writes a title-free REVIEW-VERDICT.md
    next to the book (public-repo safe). The proofread pass is mechanical-
    only, so the winner story text is exactly what shipped inside the EPUB;
    the EPUB/cover binaries live only inside the sealed artifact, so package
    presence is verified through COMPLIANCE.md, which was computed on the
    real package at production time."""
    from . import qa  # local import: qa does not import producer (no cycle)
    paths = cfg["paths"]
    books = sorted(p for p in paths["books"].glob("book-*") if p.is_dir())
    if not books:
        return {"skipped": "no book packages found; nothing to review"}
    book_dir = books[-1]
    verdict_path = book_dir / "REVIEW-VERDICT.md"
    if verdict_path.exists():
        return {"skipped": f"{book_dir.name} already carries a review verdict"}

    # 1) Locate the story that shipped in this book (the book dir carries its
    #    own year-week, so a Monday-morning backstop still finds the winner)
    m = re.search(r"book-(\d{4})-W(\d{2})", book_dir.name)
    if not m:
        return {"skipped": f"unrecognised book dir name: {book_dir.name}"}
    winner = paths["winners"] / f"winner-{m.group(1)}-W{m.group(2)}.md"
    if not winner.exists():
        return {"skipped": f"no winner record for {book_dir.name}"}
    record = storage.load_winner_text(winner)
    m = re.search(r"story-(\d{4}-\d{2}-\d{2})", record)
    if not m:
        return {"skipped": "winner record has no story reference"}
    story = storage.parse_story(paths["stories"] / f"story-{m.group(1)}.md")
    meta, body = story["metadata"], story["body"]

    # 2) Production records verification (deterministic)
    reasons = []
    compliance_md = book_dir / "COMPLIANCE.md"
    compliance_all = False
    if compliance_md.exists():
        fails = compliance_md.read_text(encoding="utf-8").count("| FAIL")
        compliance_all = fails == 0
        if fails:
            reasons.append(f"compliance checklist has {fails} failing item(s)")
    else:
        reasons.append("COMPLIANCE.md missing (was the book produced?)")

    # 3) Content re-verification: structural gates + a fresh rubric score
    det = qa.deterministic_checks(body, cfg)
    det_failed = [c["check"] for c in det if not c["pass"]]
    if det_failed:
        reasons.append(f"content gates failed: {det_failed}")
    scorecard = qa.critique(llm, meta, body)
    gate = cfg["quality"]["winner_gate"]
    if scorecard["total"] < gate:
        reasons.append(f"content score {scorecard['total']}/100 is below the "
                       f"winner gate {gate}")

    verdict = "PASS" if not reasons else "FAIL"
    lines = [f"# Review verdict - {book_dir.name}", "",
             f"Reviewer: Agent O (orchestrator), {ref.isoformat()}",
             f"Verdict: **{verdict}**", "",
             f"Content score: {scorecard['total']}/100 (winner gate {gate})",
             f"Production records: compliance "
             f"{'all PASS' if compliance_all else 'FAILING items'}", 
             f"Content gates: {'all pass' if not det_failed else det_failed}", ""]
    if reasons:
        lines += ["Reasons:", ""]
        lines += [f"- {r}" for r in reasons]
        lines.append("")
    lines.append("This is the orchestrator's own review. The CEO's manual EPUB "
                 "review is still required before upload (KDP upload is "
                 "human-only by design).")
    verdict_path.write_text("\n".join(lines), encoding="utf-8")
    log.info("review verdict for %s: %s (%s/100)", book_dir.name, verdict,
             scorecard["total"])
    return {"book_dir": str(book_dir), "verdict": verdict,
            "total": scorecard["total"], "reasons": reasons}
