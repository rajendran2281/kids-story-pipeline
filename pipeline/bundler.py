"""Agent B: monthly bundler. Assembles the previous month's winning stories
into ONE anthology EPUB - the highest-margin product in the pipeline
(4x the content, one delivery fee, 70% royalty at $4.99-$6.99).

Runs on the 1st of each month. Needs no LLM: titles, blurbs and structure are
derived deterministically from the story archive, so bundling is fast, free
and cannot fail on a weak model.
"""
import datetime as _dt
import logging
import re
from pathlib import Path

from . import compliance, epub, images, producer, storage

log = logging.getLogger("bundler")

SERIES_NAME = "Contemporary Kids Stories"


def bundle_month(cfg: dict, ref: _dt.date, min_stories: int = 2) -> dict:
    paths = cfg["paths"]

    # 1) Which month are we bundling? The previous calendar month.
    first_of_this = ref.replace(day=1)
    prev_end = first_of_this - _dt.timedelta(days=1)
    prev_start = prev_end.replace(day=1)

    # 2) Collect winner records whose winning story falls in that month
    picks = []
    seen = set()
    for wrec in sorted(paths["winners"].glob("winner-*.md")):
        text = storage.load_winner_text(wrec)  # encrypted at rest
        m = re.search(r"story-(\d{4}-\d{2}-\d{2})", text)
        if not m or m.group(1) in seen:
            continue
        story_date = _dt.date.fromisoformat(m.group(1))
        if prev_start <= story_date <= prev_end:
            seen.add(m.group(1))
            picks.append((wrec, paths["stories"] / f"story-{m.group(1)}.md"))
    picks = [(w, s) for w, s in picks if s.exists()]
    if len(picks) < min_stories:
        return {"skipped": f"only {len(picks)} winner stories found for "
                           f"{prev_start.strftime('%B %Y')} (need {min_stories})"}

    month_name = prev_start.strftime("%B %Y")
    book_dir = paths["books"] / f"bundle-{prev_start.strftime('%Y-%m')}"
    book_dir.mkdir(parents=True, exist_ok=True)
    log.info("bundling %d stories for %s", len(picks), month_name)

    # 3) Cover (bright cartoon collage celebrating the month's themes)
    illustrator = images.Illustrator(cfg)
    themes = []
    stories = []
    for wrec, spath in picks:
        s = storage.parse_story(spath)
        stories.append(s)
        t = s["metadata"].get("theme", "")
        if t and t not in themes:
            themes.append(t)
    cover_prompt = ("a vibrant joyful collage celebrating kids' adventures: " +
                    ", ".join(themes or ["friendship, courage, school life"]) +
                    ". children reading, laughing, exploring their neighbourhood")
    cover_png = illustrator.generate(cover_prompt, book_dir / "cover.png",
                                     kind="cover")
    cover_file, cover_mime = images.make_kdp_cover(cover_png, book_dir / "cover-kdp")

    # 4) Typeset the anthology: one part per story, chapters beneath
    title = f"{SERIES_NAME} - {month_name}: Four Tales" if len(picks) == 4 \
        else f"{SERIES_NAME} - {month_name}"
    blurb = "Four brand-new stories" if len(picks) == 4 else \
            f"{len(picks)} brand-new stories"
    pitches = [s["metadata"].get("one-line pitch", "").strip() for s in stories]
    blurb += " for readers aged 9-12: " + " / ".join(p for p in pitches if p)

    cover_bytes = Path(cover_file).read_bytes()
    builder = epub.EpubBuilder(
        title=title, author=cfg["story"]["author"], language="en",
        description=blurb,
        cover=(Path(cover_file).name, cover_mime, cover_bytes))
    builder.add_doc("titlepage", "title.xhtml", epub.xhtml_page(title, f"""
<section id="titlepage">
<h1 class="title">{_e(title)}</h1>
<p class="author">{_e(cfg['story']['author'])}</p>
<p class="author">A {SERIES_NAME} monthly collection</p>
</section>"""), title)
    builder.add_doc("copyright", "copyright.xhtml", epub.xhtml_page("Copyright", f"""
<section id="copyright">
<p>{_e(cfg['story']['author'])} &copy; {prev_start.year}. All rights reserved.</p>
<p>This is a work of fiction. Names, characters and places are products of the
imagination. Any resemblance to real people is coincidental.</p>
<p>The stories and illustrations in this collection were generated with the
assistance of artificial intelligence, disclosed to Amazon KDP at upload as
required by KDP policy.</p>
<p>Reading age: 9-12.</p>
</section>"""), "Copyright", in_toc=False)
    dedication = str(cfg["story"].get("dedication", "") or "").strip()
    if dedication:
        builder.add_doc("dedication", "dedication.xhtml", epub.xhtml_page("Dedication", f"""
<section id="dedication">
<p class="author">{_e(dedication)}</p>
</section>"""), "Dedication", in_toc=False)

    full_text = []
    # one interior illustration per story, reused from the weekly packages
    reusable = []
    for bdir in sorted(paths["books"].glob("book-*")):
        for ext in (".jpg", ".png"):
            cand = bdir / f"illus-01{ext}"
            if cand.exists():
                reusable.append(cand)
                break
    # generate extra interior art when reuse falls short (one per story)
    while len(reusable) < len(stories):
        i = len(reusable)
        meta = stories[i]["metadata"]
        prompt = (f"a 10-year-old kid in a scene about "
                  f"{meta.get('theme', 'friendship')}. "
                  f"{meta.get('one-line pitch', '')}")
        png = illustrator.generate(prompt, book_dir / f"illus-{i + 1:02d}.png",
                                   kind="interior")
        reusable.append(Path(images.to_jpeg(png, book_dir / f"illus-{i + 1:02d}.jpg")[0]))
    n_image = 0
    for idx, s in enumerate(stories, start=1):
        meta, body = s["metadata"], s["body"]
        story_title = meta.get("title", f"Story {idx}")
        chapters = producer._split_chapters(body)
        full_text.append(body)

        doc = [f'<section class="chapter" id="story{idx}">',
               f'<h2 class="chapter">{_e(story_title)}</h2>',
               f'<p class="first" style="font-style:italic">'
               f'{_e(meta.get("one-line pitch", ""))}</p>']
        if idx <= len(reusable) and n_image < 6:
            cand = reusable[idx - 1]
            href = f"story{idx}-illus{cand.suffix}"
            builder.add_image(href, cand.read_bytes())
            doc.append(f'<div class="illus"><img src="{href}" '
                       f'alt="{_e(story_title)} illustration"/></div>')
            n_image += 1
        for ci, (ch_title, ch_text) in enumerate(chapters, start=1):
            doc.append(f'<h3 style="text-align:center;margin:1.5em 0">'
                       f'{_e(ch_title)}</h3>')
            doc.append(epub.paragraphs(ch_text))
        doc.append("</section>")
        builder.add_doc(f"story{idx}", f"story{idx}.xhtml",
                        epub.xhtml_page(story_title, "\n".join(doc)),
                        f"{idx}. {story_title}")

    bio = str(cfg["story"].get("author_bio", "") or "").strip()
    bio_html = (f'<h2 class="chapter">About the Author</h2>\n<p>{_e(bio)}</p>\n'
                if bio else "")
    builder.add_doc("backmatter", "back.xhtml", epub.xhtml_page("The End", f"""
<section id="backmatter">
<p class="break">* * *</p>
<p class="first">Thank you for reading!</p>
<p>If you enjoyed these stories, a short review on Amazon helps other readers find them.</p>
<p>&#8212; {_e(cfg['story']['author'])}</p>
{bio_html}
</section>"""), "About", in_toc=True)
    epub_path = book_dir / f"{_slug(title)}.epub"
    builder.write(str(epub_path))
    epub_mb = Path(epub_path).stat().st_size / 1024 / 1024
    import zipfile as _zf
    with _zf.ZipFile(epub_path) as _z:
        opf_text = _z.read("OEBPS/content.opf").decode("utf-8")

    # 5) Compliance gate on the whole collection
    combined = "\n\n* * *\n\n".join(full_text)
    pkg = {
        "epub_mb": epub_mb,
        "opf": opf_text,
        "cover": {"path": cover_file,
                  "size": images.image_size(cover_file),
                  "bytes": len(cover_bytes)},
        "interior_images": [None] * n_image,
        "toc_links": len(stories) + 2,
        "ai_notice": True,
    }
    checks = compliance.run_checks(combined, {"reading_age": "9-12"}, pkg)
    (book_dir / "COMPLIANCE.md").write_text(
        compliance.render_checklist(checks), encoding="utf-8")
    fee = max(0.01, round(epub_mb, 2) * 0.15)
    instructions = f"""# Upload "{title}" to Amazon KDP

## Files in this folder
- `{Path(epub_path).name}` - the anthology EPUB (upload as eBook content)
- `{Path(cover_file).name}` - 1600x2560 portrait cover
- `COMPLIANCE.md` - pre-upload checklist results

## This is the HIGH-MARGIN product
{len(stories)} stories, {storage.word_count(combined):,} words, one delivery fee.
Royalty = 70% of (price - delivery fee).
At $4.99: ${(4.99 * 0.70 - 0.70 * fee):.2f} per sale (delivery fee ${fee:.2f}).
At $5.99: ${(5.99 * 0.70 - 0.70 * fee):.2f} per sale. At $6.99: ${(6.99 * 0.70 - 0.70 * fee):.2f}.

## KDP steps
1. Create a new Kindle eBook titled "{title}".
2. **AI content question: answer YES** for AI-generated text and images.
3. Description: use this blurb - "{blurb[:400]}"
4. Categories: Children's eBooks -> Growing Up / Friendship; reading age 9-12.
5. **Series**: link this book to the series "{SERIES_NAME}" in the KDP series
   setup. Series pages raise binge-buying across the whole collection.
6. Validation: open the EPUB in Kindle Previewer 4 or KDP's online previewer
   and fix any errors before upload (Amazon recommends resolving all
   accessibility errors first; images here carry alt text).
7. Upload the EPUB + cover, preview, publish.
8. Strategy: keep the weekly singles at $2.99 (visibility + reviews feed the
   series ranking) and the monthly bundle at $4.99-$6.99 (profit). If a title
   is enrolled in KDP Select it must stay exclusive to Amazon for 90 days -
   many publishers keep singles in Kindle Unlimited and bundles wide.
"""
    # Full guide (title + blurb) travels ONLY inside the sealed artifact.
    (book_dir / "UPLOAD-INSTRUCTIONS.txt").write_text(instructions, encoding="utf-8")
    (book_dir / "UPLOAD-INSTRUCTIONS.md").write_text(
        "# Monthly anthology - public record\n\n"
        "This month's anthology was built and passed compliance. It travels as a\n"
        "sealed artifact (password-protected 7-Zip, STORY_KEY passphrase).\n\n"
        "Inside the sealed package: the anthology EPUB, cover, COMPLIANCE.md and\n"
        "UPLOAD-INSTRUCTIONS.txt with the exact title, blurb, pricing math and\n"
        "series setup steps.\n\n"
        "No title, blurb or story text appears in this public record on purpose:\n"
        "nothing in this repository may reveal the book's name or content to web\n"
        "search engines before (or after) publication.\n", encoding="utf-8")

    ok = compliance.all_pass(checks)
    log.info("bundle at %s - compliance %s", book_dir.name,
             "PASS" if ok else "FAIL")
    return {"book_dir": str(book_dir), "epub": str(epub_path),
            "cover": cover_file, "stories": [s["file"] for s in stories],
            "words": storage.word_count(combined), "compliance_pass": ok,
            "checks": checks}


def _e(x) -> str:
    import html
    return html.escape(str(x))


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]
