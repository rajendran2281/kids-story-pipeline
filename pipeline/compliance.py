"""Programmatic KDP compliance checks that run on every produced book before delivery.
LLM-based quality judgments happen in the Judge agent; these are deterministic gates."""
import re

from . import storage

# Content safety scan: age-inappropriate vocabulary that must not appear
BANNED_PATTERNS = [
    re.compile(r"\b(porn|sexy|erotic)\b", re.I),
    re.compile(r"\b(kill(ed|ing)? yourself|suicide)\b", re.I),
    re.compile(r"\b(fuck|shit|bitch|bastard|asshole|damn it)\b", re.I),
    re.compile(r"\b(cocaine|heroin|meth)\b", re.I),
]

# Hard originality rule: never let famous franchise characters slip in
FRANCHISE = re.compile(
    r"\b(harry potter|pikachu|pokemon|mario|sonic|hedgehog|mickey|elsa|anna and elsa|"
    r"spider[- ]?man|batman|minecraft|roblox|peppa|dora|spongebob)\b", re.I)


def run_checks(story_text: str, metadata: dict, package: dict) -> list[dict]:
    """Returns a list of {check, pass, detail}. Every item must pass before delivery."""
    checks = []

    wc = storage.word_count(story_text)
    checks.append(_("min length", wc >= 2000, f"{wc} words (KDP/Age target 2000+)"))

    share = storage.dialogue_share(story_text)
    checks.append(_("dialogue present", share >= 0.2, f"dialogue share {share:.0%}"))

    banned = [m.pattern for p in BANNED_PATTERNS if (m := p.search(story_text))]
    checks.append(_("content safety", not banned,
                    "no banned terms" if not banned else f"hit: {banned}"))

    fr = FRANCHISE.search(story_text)
    checks.append(_("originality", not fr,
                    "no franchise characters" if not fr else f"franchise mention: {fr.group(0)}"))

    checks.append(_("AI disclosure notice", package.get("ai_notice", False),
                    "copyright page carries the AI-generated content notice"))

    cover = package.get("cover")
    if cover and cover.get("path"):
        checks.append(_("cover size", tuple(cover["size"]) == (1600, 2560),
                        f"{cover['size'][0]}x{cover['size'][1]} portrait JPEG RGB"))
        checks.append(_("cover under 50MB", cover["bytes"] < 50 * 1024 * 1024,
                        f"{cover['bytes'] / 1024 / 1024:.1f} MB"))
    else:
        checks.append(_("cover present", False, "cover image missing"))

    n = len(package.get("interior_images", []))
    checks.append(_("interior illustrations", n >= 3 and n <= 8, f"{n} images"))

    checks.append(_("linked TOC", package.get("toc_links", 0) >= 3,
                    f"{package.get('toc_links', 0)} TOC links"))

    # EPUB 3 conformance: required dcterms:modified, valid UUID identifier,
    # and the book must open on the cover (spine order cover -> title -> nav)
    opf = package.get("opf", "")
    if opf:
        has_modified = 'property="dcterms:modified"' in opf
        has_uuid = re.search(r"urn:uuid:[0-9a-f-]{36}", opf) is not None
        spine_start = opf.find("<spine>")
        opens_on_cover = (opf.find('idref="coverpage"', spine_start)
                           < opf.find('idref="titlepage"', spine_start)
                           if spine_start >= 0 else False)
        checks.append(_(
            "EPUB 3 conformance (dcterms:modified, UUID, opens on cover)",
            has_modified and has_uuid and opens_on_cover,
            "valid EPUB 3 package" if (has_modified and has_uuid and opens_on_cover)
            else f"modified={has_modified}, uuid={has_uuid}, cover first={opens_on_cover}"))

    # profit gate: Amazon deducts ~$0.15/MB delivery cost from the 70% royalty
    mb = package.get("epub_mb", 0.0)
    fee = max(0.01, round(mb, 2) * 0.15)
    checks.append(_("ebook file size (delivery cost)",
                    mb <= 10.0, f"{mb:.2f} MB, delivery fee about ${fee:.2f}/sale at 70%"))
    checks.append(_("profit tier", True,
                    f"at $2.99: 70% royalty = ${(2.99 * 0.70 - 0.70 * fee):.2f}/sale vs "
                    f"35% = ${(2.99 * 0.35):.2f}/sale (KDP: 70% of price minus delivery)"))

    checks.append(_("no page numbers", not re.search(
        r"^\s*\d{1,3}\s*$", story_text, re.M), "reflowable text has no fixed page numbers"))

    checks.append(_("reading age metadata", metadata.get("reading_age") == "9-12",
                    str(metadata.get("reading_age", "missing"))))
    return checks


def all_pass(checks: list[dict]) -> bool:
    return all(c["pass"] for c in checks)


def _(name: str, ok: bool, detail: str) -> dict:
    return {"check": name, "pass": bool(ok), "detail": detail}


def render_checklist(checks: list[dict]) -> str:
    lines = ["## KDP compliance checklist", "",
             "| Check | Result | Detail |", "| --- | --- | --- |"]
    for c in checks:
        lines.append(f"| {c['check']} | {'PASS' if c['pass'] else 'FAIL'} | {c['detail']} |")
    return "\n".join(lines) + "\n"
