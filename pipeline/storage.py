"""Disk storage: story archive, weekly winners, finished books.

Layout under data/:
    stories/story-YYYY-MM-DD.md      one file per daily story (metadata block + text)
    winners/winner-YYYY-WW.md        weekly selection record from the Judge
    books/book-YYYY-WW/              finished eBook package (EPUB, cover, images, record)
"""
import base64
import datetime as _dt
import hashlib
import hmac
import os
import re
from pathlib import Path

STORY_RE = re.compile(r"^story-(\d{4}-\d{2}-\d{2})\.md$")
WINNER_RE = re.compile(r"^winner-(\d{4})-W(\d{2})\.md$")

# --- Story archive encryption (KDP safety in a public repo) -----------------
# KDP will not accept books whose text is freely readable on the web, and a
# public git repo keeps every file forever. Story files are therefore stored
# encrypted at rest (AES-quality stream cipher + integrity tag, pure stdlib).
# The key comes from the STORY_KEY environment variable (a GitHub Actions
# Secret in production). Plaintext files remain readable for local dev and
# old archives: files are encrypted only when they carry the header below.

_ENC_HEADER = "-----PIPELINE-ENCRYPTED-v1-----\n"


def story_key() -> bytes | None:
    """32-byte key derived from the STORY_KEY env var, or None if unset."""
    raw = os.environ.get("STORY_KEY", "").strip().encode("utf-8")
    if not raw:
        return None
    return hashlib.sha256(raw).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _tag(key: bytes, nonce: bytes, ct: bytes) -> bytes:
    return hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]


def encrypt_text(text: str, key: bytes) -> str:
    nonce = os.urandom(16)
    data = text.encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data))))
    return _ENC_HEADER + base64.b64encode(nonce + ct + _tag(key, nonce, ct)).decode("ascii")


def decrypt_text(blob: str, key: bytes) -> str:
    raw = base64.b64decode("".join(blob.splitlines()[1:]))
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    if not hmac.compare_digest(tag, _tag(key, nonce, ct)):
        raise ValueError("STORY_KEY mismatch: integrity check failed")
    return bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct)))).decode("utf-8")


def today_ist() -> _dt.date:
    """Current date in India Standard Time (UTC+5:30)."""
    now_utc = _dt.datetime.now(_dt.timezone.utc)
    return (now_utc + _dt.timedelta(hours=5, minutes=30)).date()


def save_story(stories_dir: Path, date: _dt.date, metadata: dict, text: str) -> Path:
    """Save a story with its metadata block. Never overwrites an existing story.
    The file is stored encrypted when STORY_KEY is set (public-repo safety)."""
    path = stories_dir / f"story-{date.isoformat()}.md"
    if path.exists():
        raise FileExistsError(f"story already exists: {path.name}")
    block = "\n".join(f"{k}: {v}" for k, v in metadata.items())
    content = f"{block}\n\n---\n\n{text}\n"
    key = story_key()
    if key:
        content = encrypt_text(content, key)
    path.write_text(content, encoding="utf-8")
    return path


def parse_story(path: Path) -> dict:
    """Parse a story file into metadata dict + body text.
    Transparently decrypts files stored encrypted (needs STORY_KEY)."""
    raw = path.read_text(encoding="utf-8")
    if raw.startswith(_ENC_HEADER):
        key = story_key()
        if not key:
            raise ValueError(
                f"{path.name} is encrypted but STORY_KEY is not set; "
                "set the STORY_KEY secret/environment variable to read the archive")
        raw = decrypt_text(raw, key)
    if "\n---\n" in raw:
        head, _, body = raw.partition("\n---\n")
        metadata = {}
        for line in head.strip().splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                metadata[k.strip().lower()] = v.strip()
        return {"file": path.name, "metadata": metadata, "body": body.strip()}
    return {"file": path.name, "metadata": {}, "body": raw.strip()}


def list_stories(stories_dir: Path, since: _dt.date | None = None) -> list[Path]:
    """All story files, optionally filtered to >= since date, sorted by date."""
    out = []
    for p in sorted(stories_dir.glob("story-*.md")):
        m = STORY_RE.match(p.name)
        if m and (since is None or _dt.date.fromisoformat(m.group(1)) >= since):
            out.append(p)
    return out


def week_stories(stories_dir: Path, ref: _dt.date) -> list[Path]:
    """Stories written Monday-Friday of the week containing `ref`."""
    monday = ref - _dt.timedelta(days=ref.weekday())
    friday = monday + _dt.timedelta(days=4)
    return [p for p in list_stories(stories_dir)
            if monday <= _dt.date.fromisoformat(STORY_RE.match(p.name).group(1)) <= friday]


def recent_themes(stories_dir: Path, days: int = 10, ref: _dt.date | None = None) -> list[dict]:
    """Metadata of the most recent `days` stories, newest first, for repetition checks."""
    ref = ref or today_ist()
    cutoff = ref - _dt.timedelta(days=days)
    themes = []
    for p in reversed(list_stories(stories_dir, cutoff)):
        meta = parse_story(p)["metadata"]
        themes.append({"date": STORY_RE.match(p.name).group(1),
                       "theme": meta.get("theme", ""), "title": meta.get("title", ""),
                       "hook": meta.get("contemporary hook", meta.get("hook", ""))})
    return themes


def save_winner(winners_dir: Path, ref: _dt.date, content: str) -> Path:
    """Save the weekly winner record. Encrypted at rest when STORY_KEY is set:
    the record carries the judge's notes about the stories (plot hints, maybe
    titles), so it must be as unreadable on the public web as the stories."""
    iso_year, week, _ = ref.isocalendar()
    path = winners_dir / f"winner-{iso_year}-W{week:02d}.md"
    key = story_key()
    if key:
        content = encrypt_text(content, key)
    path.write_text(content, encoding="utf-8")
    return path


def load_winner_text(path: Path) -> str:
    """Read a winner record, decrypting transparently when it is encrypted."""
    blob = path.read_text(encoding="utf-8")
    if blob.startswith(_ENC_HEADER):
        key = story_key()
        if not key:
            raise ValueError(f"{path.name} is encrypted but STORY_KEY is not set")
        return decrypt_text(blob, key)
    return blob


def latest_winner(winners_dir: Path) -> Path | None:
    winners = sorted(winners_dir.glob("winner-*.md"))
    return winners[-1] if winners else None


def word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def dialogue_share(text: str) -> float:
    """Rough share of paragraphs containing spoken dialogue."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paras:
        return 0.0
    spoken = sum(1 for p in paras if p.startswith(('"', '"', "'", "'", "\u201c")) or
                 re.match(r'^\w+ (said|asked|replied|shouted|whispered)', p))
    return spoken / len(paras)
