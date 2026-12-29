#!/usr/bin/env python3
"""Akshara's OWN Telegram ring (v1.43): our own caller, no shared queue.

Why: CallMeBot's free Telegram-call tier is shared by the whole world and
is congested at exactly the hours we need it ("FLOOD" / "Line is busy"),
so the Sunday ring stayed best-effort. This module places the ring
ourselves: Akshara's own Telegram account (a user account logged in with
a Telethon StringSession) calls Rajendran's account DIRECTLY through
Telegram's own network - no queue, no capacity limit, no third party.
It is how CallMeBot itself works, minus the world sharing it. The media
engine is NTgCalls (py-tgcalls), the same library family official
Telegram clients use for calls; it streams an MP3 file into the call.

Flow (python3 -m pipeline.ownring):
  1. reuse weeklycall.week_status + build_script - the same casual Tamil
     briefing (title allowed: a private call to the owner's phone);
  2. synthesize it with Edge neural Tamil TTS (same voice as the v1.42
     voice note, ta-IN-PallaviNeural by default);
  3. Telethon + pytgcalls: play(target, mp3, CallConfig(timeout=60))
     places the OUTGOING 1:1 call - the owner's phone rings as a normal
     Telegram call from Akshara; when he answers, the MP3 streams; when
     it finishes, we hang up;
  4. append a title-free record (transport="own-ring") to the same
     data/status/call-log.jsonl; exit non-zero when the ring failed so
     Agent O logs the incident and the next Sunday slot retries.

A successful own-ring also satisfies the v1.42 "call" idempotency window
(weeklycall keys the call window on ok records with transport !=
"voice-note"), so CallMeBot demotes to backup AUTOMATICALLY: when the
own ring succeeds, the CallMeBot attempts in later cron slots skip;
when it fails, CallMeBot still gets its ~15 free chances. The voice
note channel is unaffected (own window).

Web-safety rules (unchanged): the briefing (with title) is never
printed, logged or committed; the session/api secrets never appear in
any output; call-log.jsonl stores week/outcome/counts/transport/detail
only. NOTE on Telegram terms: an automated user account technically
bends the Telegram ToS. Risk is kept minimal: one call per week to the
owner's own number, no mass messaging. If the Akshara account is ever
flagged, a new spare-SIM account restores the channel.

One-time setup (owner, ~10 minutes, free, ONE person's phone needed):
  1. Spare SIM -> a second Telegram account for Akshara (username e.g.
     @akshara_calls). On the owner's phone: save Akshara as a contact
     and exchange a few messages between the accounts (warm-up).
  2. Log into my.telegram.org AS AKSHARA -> api_id + api_hash.
  3. On any PC with Python (one command, prints the session string):
     python3 -c "from telethon.sync import TelegramClient; from
     telethon.sessions import StringSession; api_id=YOUR_ID;
     api_hash='YOUR_HASH'; with TelegramClient(StringSession(),
     api_id, api_hash) as c: print(StringSession.save(c.session))"
     -> enter Akshara's phone number and the login code her SIM
     receives -> copy the printed StringSession (NEVER print it
     anywhere else; it is full account access).
  4. Repo secrets: AKSHARA_SESSION (the string), AKSHARA_API_ID,
     AKSHARA_API_HASH, AKSHARA_TARGET = the owner's numeric Telegram
     id (the same number @userinfobot gave for the v1.42 voice note).
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

from . import config as config_mod
from . import weeklycall as wc
from .status import today_ist

RING_TIMEOUT_S = 60      # how long the phone rings before give-up
STREAM_TIMEOUT_S = 180   # max wait for the briefing to finish playing
POLL_S = 2.0             # poll interval while the briefing plays


def _place_call_real(mp3: Path, target: int, api_id: int, api_hash: str,
                    session: str) -> dict:
    """The real caller. Runs its own asyncio loop. All heavy imports are
    LAZY so this module (and the offline test suite) can be used on
    machines without telethon/pytgcalls. Returns {ok, detail} with a
    short, title-free detail."""
    async def _run():
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        from pytgcalls import PyTgCalls
        from pytgcalls.types import CallConfig

        client = None
        try:
            client = TelegramClient(StringSession(session), api_id,
                                    api_hash, flood_sleep_threshold=60)
            await client.connect()
            if not await client.is_user_authorized():
                return {"ok": False,
                        "detail": "own ring failed (session not authorized)"}
            calls = PyTgCalls(client)
            await calls.start()
            try:
                # positive chat_id = 1:1 private call; CallConfig.timeout is
                # the ring window: play() blocks until the call is ANSWERED
                # (then returns and streams) or raises on ring timeout.
                await calls.play(target, str(mp3),
                                 CallConfig(timeout=RING_TIMEOUT_S))
            except (asyncio.TimeoutError, TimeoutError):
                return {"ok": False,
                        "detail": "own ring not answered (nobody picked up)"}
            except Exception as exc:  # noqa: BLE001 - diagnose generically
                return {"ok": False,
                        "detail": f"own ring failed ({type(exc).__name__})"}
            waited = 0.0
            while waited < STREAM_TIMEOUT_S:
                await asyncio.sleep(POLL_S)
                waited += POLL_S
                if target not in await calls.calls():
                    return {"ok": True,
                            "detail": "own ring delivered (answered, "
                                      "briefing played)"}
            return {"ok": True,
                    "detail": "own ring delivered (stream ran to the "
                              "safety limit)"}
        except Exception as exc:  # noqa: BLE001 - report any startup error
            return {"ok": False,
                    "detail": f"own ring failed ({type(exc).__name__})"}
        finally:
            if client is not None and client.is_connected():
                await client.disconnect()
    return asyncio.run(_run())


# injectable for the offline tests (patched like wc._http_get / wc._http_post)
_ring_engine = _place_call_real


def _tts_engine(script: str, voice: str, out_path: Path) -> Path:
    """Injectable wrapper so tests can fake the synthesis."""
    return wc._tts_mp3(script, voice, out_path)


def main() -> int:
    """CLI: compose the briefing and place Akshara's own Telegram ring."""
    today = today_ist()
    cfg = config_mod.load_config()
    st = wc.week_status(cfg, today)
    script = wc.build_script(st)

    session = os.environ.get("AKSHARA_SESSION", "").strip()
    api_id = os.environ.get("AKSHARA_API_ID", "").strip()
    api_hash = os.environ.get("AKSHARA_API_HASH", "").strip()
    target = os.environ.get("AKSHARA_TARGET", "").strip()
    voice = os.environ.get("CALL_NOTE_VOICE", wc.NOTE_VOICE_DEFAULT).strip()
    dry = os.environ.get("CALL_DRY_RUN", "") == "1"
    force = os.environ.get("CALL_FORCE", "") == "1"

    print(f"week {st.get('week')}: outcome {st['outcome']}, "
          f"briefing {len(script)} chars, own-ring channel")

    if dry:
        print("dry run: own ring not placed, nothing logged")
        return 0

    if not (session and api_id and api_hash and target):
        print("AKSHARA_SESSION / AKSHARA_API_ID / AKSHARA_API_HASH / "
              "AKSHARA_TARGET missing - own ring skipped (one-time free "
              "setup: spare-SIM Telegram account for Akshara, api_id + "
              "api_hash from my.telegram.org, Telethon StringSession, "
              "owner's numeric id)")
        return 0  # not a failure: the factory keeps running without the ring

    if not force:
        age = wc._last_call_age_hours()
        if age is not None and age < wc.SKIP_WINDOW_HOURS:
            print(f"the phone already rang {age:.1f}h ago - skipping")
            return 0

    with tempfile.TemporaryDirectory(prefix="ownring-") as work:
        mp3 = Path(work) / "briefing.mp3"
        _tts_engine(script, voice, mp3)
        if not mp3.exists() or mp3.stat().st_size == 0:
            print("TTS produced no audio - own ring skipped")
            return 0
        res = _ring_engine(mp3, int(target), int(api_id), api_hash, session)

    print(f"[own-ring] {res['detail']}")   # outcome only, never the script
    wc.log_call(st, res["ok"], len(script), transport="own-ring",
                detail=res["detail"])
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
