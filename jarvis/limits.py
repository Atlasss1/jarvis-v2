"""When Claude can't answer: usage limits and other errors, handled without nagging the room.

On Dec 6 2026 the Claude subscription hit its 5-hour limit ("You've hit your 5-hour limit · resets
5:50pm (America/Denver)"). Jarvis treated that like any other failure: for two hours it said "Something
went wrong reaching Claude" out loud after nearly every phrase the mic caught, mostly room chatter,
started a new Claude session each time, and never said what was wrong or when it would work again.

Now:
- A usage limit is recognized (the error text, HTTP 429, or the SDK's rate-limit event) and Jarvis
  pauses until the reset time it was given. It says so once, with the time.
- While paused it doesn't call Claude at all. Room chatter gets silence; a phrase with its name in it
  (or anything typed) gets a short "I'm still out of Claude usage until 5:50 PM".
  After the reset time it simply tries again.
- Other errors are spoken the first time; repeats within ERROR_QUIET_SECONDS are spoken only if the
  phrase was for Jarvis. Every error, with its full text, goes to data/errors.log, so the details
  survive after the terminal is closed.

State is process-wide (voice, Discord and background jobs share one subscription), guarded by a lock.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

DATA = Path(__file__).resolve().parents[1] / "data"
ERROR_LOG = DATA / "errors.log"
ERROR_LOG_MAX = 512 * 1024  # bytes; the log is cut back to its newest half beyond this

FALLBACK_PAUSE = 15 * 60  # a limit with no reset time we can read: try again after this long
MAX_PAUSE = 8 * 24 * 3600  # never trust a reset time further out than the weekly window
REMIND_EVERY = 20  # while paused, "still out of usage" at most this often (a repeated "Jarvis?" deserves an answer)
ERROR_QUIET_SECONDS = 10 * 60  # after a spoken error, repeats within this are spoken only if addressed


class UsageLimit(RuntimeError):
    """Claude refused the request because the subscription's usage limit was reached."""

    def __init__(self, message: str = "", resets_at: Optional[float] = None, fresh: bool = True):
        super().__init__(message or "usage limit reached")
        self.message = message
        self.resets_at = resets_at
        self.fresh = fresh  # False: nothing was sent, Jarvis was already paused (see Brain.ask)


# ---------------------------------------------------------------- recognizing a limit
_LIMIT_RE = re.compile(
    r"hit your (?:[\w-]+ )*limit|usage limit|rate[ _-]?limit|out of (?:usage|extra usage|credits)"
    r"|usage credits|limit reached|too many requests|\b429\b",
    re.I,
)


def is_limit_error(text: str = "", status: Optional[int] = None) -> bool:
    """True if an error from Claude is a usage/rate limit rather than something broken."""
    return status == 429 or bool(_LIMIT_RE.search(text or ""))


_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>[ap])\.?m\.?",
    re.I,
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_reset(text: str, now: Optional[datetime] = None) -> Optional[float]:
    """The reset time in a message like "resets 5:50pm (America/Denver)" or "resets Dec 9, 5pm", as a Unix
    time in the Mac's local time zone (which is what Claude Code reports it in). None if there isn't one."""
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    now = now or datetime.fromtimestamp(_now())
    if not 1 <= int(m["h"]) <= 12 or int(m["m"] or 0) > 59:
        return None
    hour = int(m["h"]) % 12 + (12 if m["ampm"].lower() == "p" else 0)
    minute = int(m["m"] or 0)
    if m["mon"]:
        month = _MONTHS.get(m["mon"][:3].lower())
        if not month:
            return None
        try:
            when = now.replace(month=month, day=int(m["day"]), hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return None
        if when < now - timedelta(days=1):  # "resets Jan 2" said in late December
            when = when.replace(year=when.year + 1)
    else:
        when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= now:  # "resets 1am" said at 11 PM means tomorrow
            when += timedelta(days=1)
    return when.timestamp()


def say_time(ts: float, now: Optional[float] = None) -> str:
    """A reset time the way you'd say it: "5:50 PM", "tomorrow at 1 AM", "Wednesday at 9 AM"."""
    when = datetime.fromtimestamp(ts)
    clock = when.strftime("%-I:%M %p").replace(":00 ", " ")
    today = datetime.fromtimestamp(now if now is not None else _now()).date()
    days = (when.date() - today).days
    if days <= 0:
        return clock
    if days == 1:
        return f"tomorrow at {clock}"
    if days < 7:
        return f"{when:%A} at {clock}"
    return f"{when:%B} {when.day} at {clock}"


# ---------------------------------------------------------------- was it for Jarvis?
_NAME = r"(?:jarvis|drivers?|travis|service|jonas|javis|jervis|jarvas|garvis|harvis|charvis)"
_ADDRESSED = [
    re.compile(r"\bjarvis\b", re.I),  # speech-to-text already turns most mishearings into "Jarvis"
    re.compile(rf"^\W*(?:hey|hi|okay|ok|yo)[\s,]+{_NAME}\b", re.I),
]


def addressed(text: str) -> bool:
    """True if a heard phrase names Jarvis, so it was very likely meant for it."""
    return any(p.search(text or "") for p in _ADDRESSED)


# ---------------------------------------------------------------- shared state
_lock = threading.Lock()
_paused_until = 0.0  # Unix time Claude should work again; 0 = not paused
_limit_text = ""
_last_reminder = 0.0
_last_spoken_error = 0.0


def _now() -> float:
    return time.time()


def hit(err: "UsageLimit | str", resets_at: Optional[float] = None) -> float:
    """Record a usage limit. Returns the time Jarvis will try Claude again."""
    global _paused_until, _limit_text
    text = err.message if isinstance(err, UsageLimit) else str(err)
    if isinstance(err, UsageLimit) and resets_at is None:
        resets_at = err.resets_at
    now = _now()
    until = resets_at or parse_reset(text) or (now + FALLBACK_PAUSE)
    until = min(max(until, now + 30), now + MAX_PAUSE)  # sane bounds whatever the message said
    with _lock:
        _paused_until, _limit_text = until, text
    log_error("usage limit", text, f"paused until {datetime.fromtimestamp(until):%Y-%m-%d %H:%M}")
    return until


def paused_until() -> float:
    """When Claude should work again, or 0 if Jarvis isn't paused. Clears itself once the time passes."""
    global _paused_until
    with _lock:
        if _paused_until and _now() >= _paused_until:
            _paused_until = 0.0
        return _paused_until


def paused() -> bool:
    return paused_until() > 0


def clear() -> None:
    """Forget any pause (a request went through, or for tests)."""
    global _paused_until, _limit_text, _last_reminder, _last_spoken_error
    with _lock:
        _paused_until, _limit_text, _last_reminder, _last_spoken_error = 0.0, "", 0.0, 0.0


def limit_reply(until: Optional[float] = None, first: bool = False) -> str:
    """What Jarvis says about the limit."""
    until = until or paused_until()
    when = say_time(until) if until else "a little while"
    if first:
        return (f"I've hit the Claude usage limit, so I can't think until {when}. "
                "Until then I'll stay quiet unless you say my name.")
    return f"I'm still out of Claude usage until {when}."


def while_paused(text: str, typed: bool = False) -> Optional[str]:
    """Called instead of asking Claude while paused. Returns the reply to give, or None to stay quiet
    (room chatter, or it was said too recently)."""
    global _last_reminder
    if not (typed or addressed(text)):
        return None
    with _lock:
        now = _now()
        if not typed and now - _last_reminder < REMIND_EVERY:
            return None
        _last_reminder = now
    return limit_reply()


def on_limit(err: UsageLimit, text: str, typed: bool = False) -> str:
    """Called when a request just failed on a usage limit. Pauses, and returns what to say: the full
    explanation the first time, then the same rules as while_paused (so chatter gets silence)."""
    global _last_reminder
    was_paused = paused()
    until = hit(err)
    if not was_paused:
        with _lock:
            _last_reminder = _now()
        return limit_reply(until, first=True)
    return while_paused(text, typed) or ""


def reply_for(err: UsageLimit, text: str, typed: bool = False) -> str:
    """What to say for a UsageLimit raised by Brain.ask ("" = stay quiet)."""
    if err.fresh:
        return on_limit(err, text, typed)
    return while_paused(text, typed) or ""


def on_error(err: BaseException, text: str, typed: bool = False) -> str:
    """Any other failure. Logged in full; spoken the first time, then within ERROR_QUIET_SECONDS only
    if the phrase was for Jarvis. Returns the reply, or "" to stay quiet."""
    global _last_spoken_error
    log_error("error", f"{type(err).__name__}: {err}", f"heard: {text[:200]}")
    with _lock:
        now = _now()
        if not typed and not addressed(text) and now - _last_spoken_error < ERROR_QUIET_SECONDS:
            return ""
        _last_spoken_error = now
    return "Something went wrong reaching Claude. I wrote the details to the error log."


def succeeded() -> None:
    """A request went through: the pause, if any, is over."""
    global _paused_until, _last_spoken_error
    with _lock:
        _paused_until, _last_spoken_error = 0.0, 0.0


def status() -> dict:
    """For the HUD and tools: {"paused": bool, "until": ts, "message": str}."""
    until = paused_until()
    with _lock:
        return {"paused": bool(until), "until": until, "message": _limit_text if until else ""}


# ---------------------------------------------------------------- the error log
def log_error(kind: str, text: str, extra: str = "") -> None:
    """Append one line to data/errors.log (never raises)."""
    if os.getenv("JARVIS_ERROR_LOG", "on").strip().lower() in {"off", "0", "false", "no"}:
        return
    try:
        DATA.mkdir(exist_ok=True)
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [{kind}] {' '.join(str(text).split())}"
        if extra:
            line += f" | {' '.join(str(extra).split())}"
        with _lock:
            if ERROR_LOG.exists() and ERROR_LOG.stat().st_size > ERROR_LOG_MAX:
                keep = ERROR_LOG.read_bytes()[-ERROR_LOG_MAX // 2:]
                ERROR_LOG.write_bytes(keep[keep.find(b"\n") + 1:])
            with ERROR_LOG.open("a", encoding="utf-8") as f:
                f.write(line[:2000] + "\n")
    except Exception:
        pass
