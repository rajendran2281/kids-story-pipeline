"""EPUB 3 builder using only the standard library (zipfile): full control over the
professional typesetting, no heavyweight dependencies. Produces a reflowable,
KDP-accepted eBook: linked TOC, embedded cover, stylesheet, page-break chapters.
"""
import datetime as _dt
import html
import posixpath
import uuid
import zipfile

CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""

STYLESHEET = """body { font-family: serif; line-height: 1.5; margin: 0 5%; }
h1.title { text-align: center; margin-top: 35%; font-size: 2em; }
p.author { text-align: center; font-style: italic; }
section { page-break-before: always; }
section#titlepage { page-break-before: auto; }
p.first { text-indent: 0; }
p { text-indent: 1.2em; margin: 0; }
p.break { text-align: center; text-indent: 0; margin: 1em 0; }
nav#toc ol { list-style: none; padding-left: 0.5em; }
nav#toc li { margin: 0.4em 0; }
div.illus { text-align: center; margin: 1.2em 0; page-break-inside: avoid; }
div.illus img { max-width: 100%; max-height: 95vh; }
p.caption { text-align: center; font-style: italic; font-size: 0.9em;
             text-indent: 0; color: #444; }
section#copyright p, section#backmatter p { text-indent: 0; margin: 0.4em 0; }
h2.chapter { text-align: center; margin: 2.5em 0 1.5em; font-size: 1.4em; }
"""


def xhtml_page(title: str, body: str, lang: str = "en") -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}">
<head><meta charset="utf-8"/><title>{html.escape(title)}</title>
<link rel="stylesheet" type="text/css" href="style.css"/></head>
<body>
{body}
</body>
</html>"""


def paragraphs(text: str) -> str:
    """Render story paragraphs with typesetting rules: no indent on the first
    paragraph, indented after, centered scene breaks."""
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    out, first = [], True
    for b in blocks:
        is_break = b.strip("* ").strip() == "" or b.strip() == "* * *"
        if is_break:
            out.append('<p class="break">* * *</p>')
            first = True
            continue
        cls = ' class="first"' if first else ""
        out.append(f"<p{cls}>{html.escape(b).replace(chr(10), ' ')}</p>")
        first = False
    return "\n".join(out)


class EpubBuilder:
    """Assemble an EPUB 3: add chapters/images, then write a valid zip."""

    def __init__(self, title: str, author: str, language: str = "en",
                 description: str = "", cover: tuple[str, str, bytes] | None = None):
        """cover = (href, mime, bytes) embedded as the book's cover image."""
        self.title = title
        self.author = author
        self.language = language
        self.description = description
        self.cover = cover
        self.docs: list[dict] = []     # {id, href, title, in_toc}
        self.media: list[tuple] = []   # (href, bytes, mime, properties)

    def add_doc(self, doc_id: str, href: str, xhtml: str, title: str,
                in_toc: bool = True) -> None:
        self.docs.append({"id": doc_id, "href": href, "title": title, "in_toc": in_toc})
        self.media.append((href, xhtml.encode("utf-8"), "application/xhtml+xml", None))

    def add_image(self, href: str, data: bytes) -> None:
        ext = posixpath.splitext(href)[1].lower()
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "svg": "image/svg+xml"}.get(ext.lstrip("."), "application/octet-stream")
        self.media.append((href, data, mime, None))

    def write(self, out_path: str) -> str:
        manifest_items, spine_items, toc_entries = [], [], []

        if self.cover:
            href, mime, data = self.cover
            self.add_image(href, data)
            manifest_items.append(
                f'<item id="cover-img" href="{href}" media-type="{mime}" '
                'properties="cover-image"/>')
            cover_doc = xhtml_page(self.title, f"""<div class="illus">
<img src="{href}" alt="{html.escape(self.title)} cover"/></div>""", self.language)
            self.add_doc("coverpage", "cover-page.xhtml", cover_doc, self.title, in_toc=False)

        self.media.append(("style.css", STYLESHEET.encode("utf-8"), "text/css", None))
        manifest_items.append(
            '<item id="css" href="style.css" media-type="text/css"/>')

        nav_body = ['<nav epub:type="toc" id="toc">', "<h1>Contents</h1>", "<ol>"]
        for d in self.docs:
            manifest_items.append(
                f'<item id="{d["id"]}" href="{d["href"]}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="{d["id"]}"/>')
            if d["in_toc"]:
                nav_body.append(f'<li><a href="{d["href"]}">{html.escape(d["title"])}</a></li>')
                toc_entries.append(f'<navLabel><text>{html.escape(d["title"])}</text></navLabel>'
                                   f'<content src="{d["href"]}"/>')
        nav_body.append("</ol></nav>")

        nav_xhtml = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{self.language}">
<head><meta charset="utf-8"/><title>Contents</title>
<link rel="stylesheet" type="text/css" href="style.css"/></head>
<body>
{chr(10).join(nav_body)}
</body>
</html>"""
        manifest_items.append(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
            'properties="nav"/>')

        # Professional reading order: cover, title page, TOC, copyright,
        # chapters, back matter (the cover doc was appended last, move it first)
        if self.cover:
            spine_items.insert(0, spine_items.pop())
        spine_items.insert(2 if self.cover else 1, '<itemref idref="nav"/>')

        # EPUB 3 conformance: a real UUID (stable per title), the REQUIRED
        # dcterms:modified timestamp, and the legacy <meta name="cover">
        # that older Kindle conversion reads.
        book_uuid = uuid.uuid5(uuid.NAMESPACE_URL,
                               "kids-story-pipeline:" + self.title)
        modified = _dt.datetime.now(_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

        opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:uuid:{book_uuid}</dc:identifier>
    <dc:title>{html.escape(self.title)}</dc:title>
    <dc:creator>{html.escape(self.author)}</dc:creator>
    <dc:language>{self.language}</dc:language>
    <dc:description>{html.escape(self.description)}</dc:description>
    <meta property="dcterms:modified">{modified}</meta>
    <meta name="cover" content="cover-img"/>
  </metadata>
  <manifest>
{chr(10).join('    ' + m for m in manifest_items)}
  </manifest>
  <spine>
{chr(10).join('    ' + s for s in spine_items)}
  </spine>
</package>"""

        with zipfile.ZipFile(out_path, "w") as z:
            # mimetype must be the FIRST entry, STORED uncompressed
            z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                       compress_type=zipfile.ZIP_STORED)
            z.writestr("META-INF/container.xml", CONTAINER_XML)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/nav.xhtml", nav_xhtml)
            for href, data, mime, _ in self.media:
                z.writestr(f"OEBPS/{href}", data)
        return out_path
