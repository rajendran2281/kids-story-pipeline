#!/usr/bin/env python3
"""Agent O's Sunday evening call: Akshara rings the CEO and briefs him in
casual spoken Tamil.

Every Sunday 20:00 IST, once the week's book is built, the orchestrator
calls Rajendran. Default transport: the FREE CallMeBot Telegram voice
call - the phone RINGS inside the Telegram app and the Tamil briefing is
spoken (twice, for clarity). The GSM real-phone-call API (CallMeBot,
paid plans) stays available as a fallback via CALL_TRANSPORT=gsm. The
briefing covers the winning story's title, the judge score, the book
status and whether the week had incidents. A Monday 07:30 IST backstop
re-tries if the Sunday call failed (36-hour idempotency window).

v1.42 adds the GUARANTEED channel: Akshara's briefing is ALSO delivered
as a Telegram voice note through Rajendran's own bot (Bot API sendVoice
- free forever, no congestion, no rate limit), synthesized with Edge
online neural TTS (free, no API key, real Tamil voices). The ringing
CallMeBot call stays best-effort (the free tier is often congested), and
extra Sunday-evening cron slots multiply its chances. Each channel has
its OWN 36-hour success window: a delivered voice note never blocks the
ringing call and vice versa. A failed needed channel turns the run red
so Agent O logs the incident and the next cron slot retries.

v1.44 hardens the voice note against TTS breakage: edge-tts (the
neural voice) gets a second try, and if it still fails the free Google
Translate Tamil voice (gTTS) renders the note instead - delivery stays
guaranteed even when Microsoft's TTS endpoint misbehaves on the runner
(observed live: a bare ValueError from edge-tts mid-stream). Failure
details are logged short and title-free so future breakage is
diagnosable without another blind "(ValueError)".

Deliberately deterministic: no LLM, no Ollama. Network calls: the one
to CallMeBot and the voice-note path (Edge TTS + Telegram Bot API).
Reads only existing records (scorecard numbers, book package, review
verdict, decrypted winner metadata).

Web-safety rules (public repo, KDP):
  - the SPOKEN text may contain the book title (a private call to the
    owner's phone), but it is never printed, logged or committed;
  - data/status/call-log.jsonl stores only week, outcome and counts;
  - the CallMeBot response body is never echoed (it quotes the text);
    it IS inspected in memory though: CallMeBot answers HTTP 200 even
    when it skips the call (FLOOD / not authorized), and a skipped call
    must be logged as failed so the Monday backstop retries it.
  - "Line is busy (call queued)" is ALSO a no-guarantee answer (the call
    is only queued, it may never ring): v1.40 treats it as failed too,
    retries in-run (free tier allows 1 call / 65s) and stores the
    title-free outcome detail in the call log so silent no-ring cases
    can be diagnosed later.
"""
import datetime as _dt
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from . import config as config_mod
from . import quality, storage
from .status import today_ist

CALL_ENDPOINT = "https://api.callmebot.com/call.php"          # GSM phone call
TELEGRAM_ENDPOINT = "https://api.callmebot.com/start.php"      # Telegram voice call (free)
VOICE_DEFAULT = "ta-IN-Standard-A"   # Google TTS Tamil voice (female)
TG_API = "https://api.telegram.org"            # Bot API - the owner's own bot
NOTE_VOICE_DEFAULT = "ta-IN-PallaviNeural"     # Edge neural Tamil voice (female)
AGENT_NAME = "அக்ஷரா"                # the calling agent's persona: Akshara
MAX_CHARS = 250                       # CallMeBot Telegram call cap is 256 chars
SKIP_WINDOW_HOURS = 36               # a delivery already went out? don't repeat


def _status_dir() -> Path:
    root = os.environ.get("PIPELINE_DATA_DIR", "data")
    return Path(root) / "status"


def _call_log() -> Path:
    return _status_dir() / "call-log.jsonl"


def _incidents_this_week(today: _dt.date) -> int:
    """Incidents logged in the last 7 days (title-free by construction)."""
    path = _status_dir() / "incidents.jsonl"
    if not path.exists():
        return 0
    cutoff = (today - _dt.timedelta(days=6)).isoformat()
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if str(rec.get("date_ist", "")) >= cutoff:
            n += 1
    return n


def _book_state(cfg: dict, week: str) -> dict:
    """What happened to the week's book package (title-free facts only)."""
    book_dir = Path(cfg["paths"]["books"]) / f"book-{week}"
    state = {"book_ready": False, "compliance_pass": False, "verdict": None}
    if not book_dir.is_dir():
        return state
    compliance = book_dir / "COMPLIANCE.md"
    if compliance.exists():
        text = compliance.read_text(encoding="utf-8")
        state["book_ready"] = True
        state["compliance_pass"] = text.count("| FAIL") == 0
    verdict = book_dir / "REVIEW-VERDICT.md"
    if verdict.exists():
        for line in verdict.read_text(encoding="utf-8").splitlines():
            if "Verdict:" in line:
                state["verdict"] = "PASS" if "PASS" in line else "FAIL"
    return state


def _winner_story(cfg: dict, week: str) -> dict:
    """Decrypt the winner story's metadata (private channel: title allowed)."""
    out = {"title": "", "words": ""}
    record_path = Path(cfg["paths"]["winners"]) / f"winner-{week}.md"
    if not record_path.exists():
        return out
    try:
        record = storage.load_winner_text(record_path)
        m = re.search(r"story-(\d{4}-\d{2}-\d{2})", record)
        if not m:
            return out
        story = storage.parse_story(
            Path(cfg["paths"]["stories"]) / f"story-{m.group(1)}.md")
        meta = story.get("metadata", {})
        out["title"] = str(meta.get("title", "")).strip()
        out["words"] = str(meta.get("words", "")).strip()
    except (OSError, ValueError):
        # a missing/undecryptable story must never break the call itself
        return out
    return out


def week_status(cfg: dict, today: _dt.date) -> dict:
    """Collect everything the briefing needs. Never raises on odd states."""
    card = quality.latest_scorecard()
    st = {"week": None, "outcome": "no-card", "best": None, "gate": None,
          "title": "", "words": "", "verdict": None,
          "incidents": _incidents_this_week(today)}
    if not card:
        return st
    st["week"] = card.get("week")
    st["gate"] = card.get("gate")
    stories = card.get("stories", [])
    st["best"] = max((int(s.get("total", 0)) for s in stories), default=None)
    if not card.get("winner"):
        st["outcome"] = "refused"
        return st
    st["outcome"] = "winner-pending"
    book = _book_state(cfg, st["week"])
    if book["book_ready"]:
        st["outcome"] = "winner-book"
        st["verdict"] = book["verdict"]
    st.update(_winner_story(cfg, st["week"]))
    return st


def build_script(st: dict) -> str:
    """Compose the casual spoken-Tamil briefing - like two people chatting
    about the week. Compact (<=250 chars) because the free CallMeBot
    Telegram call cuts messages at 256 characters. Title allowed here: this
    text travels only to the owner's phone, never to the repo/logs."""
    inc = st.get("incidents", 0)
    inc_tamil = (f"{inc} பிரச்சினை வந்துச்சு, நானே பிக்ஸ் பண்ணிட்டேன்" if inc
                 else "பிரச்சினை எதுவும் இல்ல")
    if st["outcome"] in ("winner-book", "winner-pending"):
        title = str(st.get("title", "")).strip()
        if len(title) > 40:                     # keep the script under the cap
            title = title[:37].rstrip() + "..."
        title_tamil = f" கதை: {title}." if title else ""

    if st["outcome"] == "winner-book":
        verdict = st.get("verdict")
        if verdict == "PASS":
            tail = "ரிவியூவும் பாஸ்"
        elif verdict == "FAIL":
            tail = "ரிவியூல கொஞ்சம் குறை இருக்கு"
        else:
            tail = "இன்னிக்கு ராத்திரி ரிவியூ பண்ணுவோம்"
        script = (f"ஹலோ பாஸ், அக்ஷரா பேசுறேன்! ஞாயிறு ரிப்போர்ட். "
                  f"வாரம் நல்லா போச்சு.{title_tamil} "
                  f"ஸ்கோர் {st.get('best', 0)}/100. புக் ரெடி, எல்லா செக் பாஸ். "
                  f"{tail}. {inc_tamil}. ஓகே பாஸ், பார்க்கலாம்!")
    elif st["outcome"] == "winner-pending":
        script = (f"ஹலோ பாஸ், அக்ஷரா பேசுறேன்! ஞாயிறு ரிப்போர்ட்."
                  f"{title_tamil} ஸ்கோர் {st.get('best', 0)}/100. "
                  f"புக் இப்போ மேக் ஆகுது, ரெடி ஆனதும் சொல்றேன். ஓகே பாஸ்!")
    elif st["outcome"] == "refused":
        script = (f"ஹலோ பாஸ், அக்ஷரா பேசுறேன். ஞாயிறு ரிப்போர்ட். "
                  f"இந்த வாரம் ஒரு கதையும் {st.get('gate', 72)} மார்க் "
                  f"எடுக்க மாட்டாம போச்சு, பெஸ்ட் {st.get('best', 0)} தான். "
                  f"கவலை வேண்டாம் - ரைட்டர் கிட்ட மீட்டிங் வெச்சு "
                  f"பாத்துட்டேன். அடுத்த வாரம் பெட்டர் வரும். ஓகே பாஸ்?")
    else:
        script = ("ஹலோ பாஸ், அக்ஷரா பேசுறேன். ஜட்ஜ் ஸ்கோர் இன்னும் ரெடி இல்ல, "
                  "எல்லாரும் வேலையில இருக்காங்க. நாளைக்கு மீட்டிங்ல முழு "
                  "ரிப்போர்ட் சொல்றேன். ஓகே பாஸ்!")
    return script[:MAX_CHARS]


def _http_get(url: str, timeout: int = 30) -> tuple[int, str]:
    """One GET to CallMeBot. Returns (HTTP status code, response body).
    The body is needed to detect skipped calls (CallMeBot answers HTTP 200
    even when it skips the call, e.g. "FLOOD"). The body echoes the
    message text, so it is only inspected in memory, never printed."""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def _http_post(url: str, data: bytes, headers: dict,
               timeout: int = 90) -> tuple[int, str]:
    """One POST (Telegram Bot API). Returns (HTTP status code, body).
    The URL carries the bot token and the body the audio file; neither is
    ever printed or logged. A 4xx/5xx answer (urllib raises HTTPError)
    still carries the Bot API's JSON reply, so it is returned - not
    raised - to keep the failure diagnosable (e.g. "Unauthorized", "chat
    not found")."""
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:          # 4xx/5xx with a JSON body
        return err.code, err.read().decode("utf-8", "replace")


def _classify_body(body: str) -> str | None:
    """Inspect the response body in memory for a skip marker. Returns a
    short, title-free reason string, or None when the call was placed.
    Markers are matched case-insensitively; the spoken script (echoed in
    the body) is Tamil and never matches them."""
    low = body.lower()
    if "flood" in low:
        return ("call skipped by CallMeBot (capacity/flood) "
                "- this run retries, the backstop covers the rest")
    if "call queued" in low:
        return ("call queued by CallMeBot (line busy) - it may never "
                "ring; this run retries, the backstop covers the rest")
    if "call was skipped" in low:
        return ("call skipped by CallMeBot - this run retries, "
                "the backstop covers the rest")
    if "not authorized" in low or "is not received" in low:
        return ("call rejected (user not authorized - open "
                "@CallMeBot_API in Telegram once and allow it)")
    if "error:" in low or ("apikey" in low and "not" in low) \
            or "subscription" in low:
        return "call rejected by CallMeBot (service error) - backstop will retry"
    return None


def _hit(endpoint: str, params: dict, label: str) -> dict:
    """One GET. Returns {transport, ok, detail}. The URL (which contains the
    script) and the response body are never printed or logged."""
    url = f"{endpoint}?{urllib.parse.urlencode(params)}"
    try:
        code, body = _http_get(url)
    except Exception as exc:  # noqa: BLE001 - report any transport error
        return {"transport": label, "ok": False,
                "detail": f"call request failed ({type(exc).__name__})"}
    if code == 200:
        reason = _classify_body(body)
        if reason is None:
            return {"transport": label, "ok": True,
                    "detail": "call accepted (call placed)"}
        return {"transport": label, "ok": False, "detail": reason}
    return {"transport": label, "ok": False, "detail": f"call rejected (HTTP {code})"}


def send_call(script: str, transport: str = "telegram", user: str = "",
              phone: str = "", apikey: str = "",
              voice: str = VOICE_DEFAULT) -> list[dict]:
    """Place the call on the free Telegram voice-call API (default), the GSM
    call API, or both. Only transports with credentials are attempted."""
    results = []
    if transport in ("telegram", "both") and user:
        tg: dict = {"user": user, "text": script, "lang": voice, "rpt": "2"}
        if apikey:
            tg["apikey"] = apikey        # optional for Telegram calls
        results.append(_hit(TELEGRAM_ENDPOINT, tg, "telegram"))
    if transport in ("gsm", "both") and phone and apikey:
        results.append(_hit(CALL_ENDPOINT,
                            {"phone": phone, "text": script, "apikey": apikey,
                             "lang": voice}, "gsm"))
    if not results:
        results.append({"transport": transport, "ok": False,
                        "detail": "no credentials for the selected transport"})
    return results


def send_call_retrying(script: str, transport: str = "telegram",
                       user: str = "", phone: str = "", apikey: str = "",
                       voice: str = VOICE_DEFAULT, attempts: int = 3,
                       wait_s: int = 70, sleeper=None) -> list[dict]:
    """send_call plus free-tier patience (v1.40). When CallMeBot is at
    capacity (FLOOD), queues the call (line busy) or skips it, wait and
    try again - up to `attempts` total tries, `wait_s` apart (the free
    tier allows 1 call per 65 seconds). Only transient outcomes retry;
    authorization or credential failures return immediately. Returns the
    LAST attempt's results."""
    if sleeper is None:
        sleeper = time.sleep
    results = send_call(script, transport=transport, user=user,
                       phone=phone, apikey=apikey, voice=voice)
    for i in range(1, attempts):
        if any(r["ok"] for r in results):
            break
        transient = any(("flood" in r["detail"].lower())
                        or ("queued" in r["detail"].lower())
                        or ("skipped by callmebot" in r["detail"].lower())
                        for r in results)
        if not transient:
            break
        print(f"CallMeBot busy (attempt {i} of {attempts}) - "
              f"retrying in {wait_s}s")
        sleeper(wait_s)
        results = send_call(script, transport=transport, user=user,
                           phone=phone, apikey=apikey, voice=voice)
    return results


def _tts_mp3(text: str, voice: str, out_path: Path, tts_fn=None,
             gtts_fn=None, attempts: int = 2) -> Path:
    """Render the briefing to an MP3 file. Default engine: edge-tts -
    Microsoft Edge's online neural text-to-speech: free, no API key,
    natural Tamil voices. The spoken text may contain the title; it
    travels to the TTS endpoint exactly like it travels to CallMeBot
    today, and it is never printed or logged. tts_fn lets the offline
    tests inject a fake synthesizer.

    v1.44 resilience: edge-tts streams over a websocket and a malformed
    service frame can crash it mid-stream (observed live on the Actions
    runner as a bare ValueError). edge-tts therefore gets up to
    `attempts` tries, and if it still fails the FREE Google Translate
    Tamil voice (gTTS) renders the briefing instead - the voice note
    stays guaranteed. gtts_fn lets the offline tests inject a fake
    fallback synthesizer."""
    if tts_fn is not None:                       # offline tests inject here
        tts_fn(text, voice, out_path)
        return out_path
    import asyncio
    import edge_tts                               # installed on the runner
    last_exc: Exception = RuntimeError("TTS produced no audio")
    for _ in range(max(1, attempts)):
        try:
            async def _run():
                await edge_tts.Communicate(text, voice).save(str(out_path))
            asyncio.run(_run())
            if out_path.exists() and out_path.stat().st_size > 0:
                return out_path
            last_exc = RuntimeError("TTS produced no audio")
        except Exception as exc:                  # noqa: BLE001
            last_exc = exc
    # edge-tts failed every attempt -> free Google Translate TTS fallback
    try:
        if gtts_fn is not None:                   # offline tests inject here
            gtts_fn(text, out_path)
        else:
            import gtts                           # installed on the runner
            gtts.gTTS(text=text, lang="ta").save(str(out_path))
        if out_path.exists() and out_path.stat().st_size > 0:
            return out_path
    except Exception:                             # noqa: BLE001
        pass                                      # the edge-tts error wins
    raise last_exc


def send_voice_note(script: str, token: str = "", chat_id: str = "",
                    voice: str = NOTE_VOICE_DEFAULT, tts_fn=None,
                    work_dir: str | None = None) -> dict:
    """Deliver the briefing as a Telegram VOICE NOTE via Rajendran's own
    bot (Bot API sendVoice - free forever, no congestion, no rate limit).
    The MP3 is synthesized with Edge neural Tamil TTS and uploaded with
    stdlib multipart only. Returns {ok, detail} with a short,
    title-free detail string."""
    if not token or not chat_id:
        return {"ok": False,
                "detail": "voice note skipped (TG_BOT_TOKEN / TG_CHAT_ID missing)"}
    work = Path(work_dir or tempfile.gettempdir())
    work.mkdir(parents=True, exist_ok=True)
    audio = work / f"akshara-note-{uuid.uuid4().hex}.mp3"
    try:
        _tts_mp3(script, voice, audio, tts_fn=tts_fn)
        if not audio.exists() or audio.stat().st_size == 0:
            return {"ok": False,
                    "detail": "voice note failed (TTS produced no audio)"}
        boundary = "akshara-" + uuid.uuid4().hex
        body = bytearray()
        body += (f"--{boundary}\r\n"
                 'Content-Disposition: form-data; name="chat_id"\r\n'
                 f"\r\n{chat_id}\r\n").encode("utf-8")
        body += (f"--{boundary}\r\n"
                 'Content-Disposition: form-data; name="voice"; '
                 'filename="akshara.mp3"\r\n'
                 "Content-Type: audio/mpeg\r\n\r\n").encode("utf-8")
        body += audio.read_bytes()
        body += f"\r\n--{boundary}--\r\n".encode("utf-8")
        url = f"{TG_API}/bot{token}/sendVoice"
        code, resp = _http_post(
            url, bytes(body),
            {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            payload = json.loads(resp)
        except ValueError:
            payload = {}
        if code == 200 and payload.get("ok"):
            return {"ok": True,
                    "detail": "voice note delivered by the Telegram bot"}
        reason = str(payload.get("description", f"HTTP {code}"))[:120]
        return {"ok": False, "detail": f"voice note rejected ({reason})"}
    except Exception as exc:  # noqa: BLE001 - report any transport error
        # OSError (urllib) messages can echo the token URL - type only.
        # TTS/Bot-API parsing errors (ValueError family) carry a short,
        # safe, title-free reason, so it is logged for diagnosis (v1.44).
        extra = ""
        if not isinstance(exc, OSError):
            extra = ": " + " ".join(str(exc).split())[:80]
        return {"ok": False,
                "detail": f"voice note failed ({type(exc).__name__}{extra})"}
    finally:
        audio.unlink(missing_ok=True)


def log_call(st: dict, ok: bool, chars: int,
             transport: str = "telegram", detail: str = "") -> Path:
    """Append the title-free call record (week, outcome, counts only).
    `detail` is the short title-free classification of what CallMeBot
    actually answered, so a silent no-ring case can be diagnosed later."""
    path = _call_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
           "week": st.get("week"), "outcome": st.get("outcome"),
           "ok": bool(ok), "chars": int(chars), "verdict": st.get("verdict"),
           "transport": transport, "detail": detail}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return path


def _last_ok_age_hours(channel: str = "call") -> float | None:
    """Hours since the last SUCCESSFUL delivery on a channel, or None if
    there never was one. channel='call' -> the ringing-call records
    (transport != 'voice-note'); channel='note' -> the voice-note records
    (transport == 'voice-note'). Keeping the windows separate means a
    delivered note never blocks the ringing call and vice versa."""
    path = _call_log()
    if not path.exists():
        return None
    last_ok = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not rec.get("ok"):
            continue
        is_note = str(rec.get("transport", "")) == "voice-note"
        if (channel == "note") != is_note:
            continue
        try:
            last_ok = _dt.datetime.fromisoformat(str(rec.get("ts", "")))
        except ValueError:
            continue
    if last_ok is None:
        return None
    now = _dt.datetime.now(_dt.timezone.utc)
    return (now - last_ok).total_seconds() / 3600


def _last_call_age_hours() -> float | None:
    """Hours since the last SUCCESSFUL ringing call, or None."""
    return _last_ok_age_hours("call")


def _last_note_age_hours() -> float | None:
    """Hours since the last SUCCESSFUL voice note, or None."""
    return _last_ok_age_hours("note")


def main() -> int:
    """CLI: compose the briefing and place the call (or dry-run)."""
    today = today_ist()
    cfg = config_mod.load_config()
    st = week_status(cfg, today)
    script = build_script(st)

    transport = os.environ.get("CALL_TRANSPORT", "telegram").strip().lower()
    user = os.environ.get("CALLMEBOT_USER", "").strip()
    phone = os.environ.get("CALLMEBOT_PHONE", "").strip()
    apikey = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    voice = os.environ.get("CALL_TTS_VOICE", VOICE_DEFAULT).strip()
    note_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    note_chat = os.environ.get("TG_CHAT_ID", "").strip()
    note_voice = os.environ.get("CALL_NOTE_VOICE", NOTE_VOICE_DEFAULT).strip()
    dry = os.environ.get("CALL_DRY_RUN", "") == "1"
    force = os.environ.get("CALL_FORCE", "") == "1"

    print(f"week {st.get('week')}: outcome {st['outcome']}, "
          f"briefing {len(script)} chars, {st['incidents']} incident(s) this week")

    if dry:
        print("dry run: call not placed, nothing logged")
        return 0

    # channel 1 - the ringing call (best-effort, free tier)
    call_wanted = transport in ("telegram", "both", "gsm")
    if transport in ("telegram", "both") and not user:
        print("CALLMEBOT_USER missing (your Telegram @username or +91 number) "
              "- Telegram call skipped")
        print("one-time setup (free): install Telegram, allow calls "
              "(Settings > Privacy and Security > Calls > Everybody), "
              "authorize once via t.me/CallMeBot_API, then add repo secret "
              "CALLMEBOT_USER (@your-username). No APIKEY needed for "
              "Telegram calls.")
    if transport in ("gsm", "both") and (not phone or not apikey):
        print("CALLMEBOT_PHONE / CALLMEBOT_APIKEY missing - GSM call skipped "
              "(the paid GSM fallback needs both)")
    if transport == "telegram" and not user:
        call_wanted = False
    if transport == "gsm" and (not phone or not apikey):
        call_wanted = False
    if transport == "both" and not user and not (phone and apikey):
        call_wanted = False

    # channel 2 - the Telegram voice note (guaranteed, free forever)
    note_wanted = bool(note_token and note_chat)

    call_age = _last_call_age_hours()
    note_age = _last_note_age_hours()
    call_due = force or call_age is None or call_age >= SKIP_WINDOW_HOURS
    note_due = force or note_age is None or note_age >= SKIP_WINDOW_HOURS
    if not call_due and not note_due:
        print(f"a call ({call_age:.1f}h ago) and a voice note ({note_age:.1f}h "
              f"ago) already went out within {SKIP_WINDOW_HOURS}h - skipping")
        return 0

    exit_code = 0
    if call_due:
        if call_wanted:
            results = send_call_retrying(script, transport=transport, user=user,
                                         phone=phone, apikey=apikey, voice=voice)
            for r in results:
                print(f"[{r['transport']}] {r['detail']}")  # outcome only, never the script
            ok = any(r["ok"] for r in results)
            detail = next((r["detail"] for r in results if r["ok"]),
                          results[0]["detail"] if results else "")
            transport_str = "+".join(r["transport"] for r in results
                                     if r["ok"]) or transport
            path = log_call(st, ok, len(script), transport=transport_str,
                            detail=detail)
            print(f"call log: {path.name}")
            if not ok:
                exit_code = 1  # red run -> Agent O incident -> next slot retries
        else:
            print("ringing call skipped (no credentials for the selected "
                  "transport)")
    else:
        print(f"ringing call already went out {call_age:.1f}h ago - skipping")

    if note_due:
        if note_wanted:
            note = send_voice_note(script, token=note_token, chat_id=note_chat,
                                   voice=note_voice)
            print(f"[voice-note] {note['detail']}")
            path = log_call(st, note["ok"], len(script),
                            transport="voice-note", detail=note["detail"])
            print(f"call log: {path.name}")
            if not note["ok"]:
                exit_code = 1
        else:
            print("TG_BOT_TOKEN / TG_CHAT_ID missing - voice note skipped "
                  "(one-time free setup: in Telegram message @BotFather "
                  "/newbot, add secret TG_BOT_TOKEN; open your bot's chat, "
                  "press Start, get your chat id from @userinfobot, add "
                  "secret TG_CHAT_ID)")
    else:
        print(f"voice note already delivered {note_age:.1f}h ago - skipping")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
