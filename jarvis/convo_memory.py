"""Conversation memory: short summaries of past conversations, so Jarvis remembers across restarts.

The HUD bus already logs every message to data/conversation.jsonl. This module turns finished
stretches of that log ("sessions", split wherever nobody spoke for GAP_SECONDS) into short summaries
(topics, decisions, pending items) kept in data/conversation_summaries.json, and builds the
"your recent conversations" block that brain.py appends to the system prompt.

Summaries are written:
- when the user quits Jarvis (runs while it says goodbye; Ctrl-C or a timeout skips it),
- in the background on startup, for anything a crash, Ctrl-C or logout left unsummarized,
- in the background after "reset", and when the user comes back after a long gap.

Everything is bounded:
- the store keeps at most MAX_KEPT summaries of at most SUMMARY_CHARS each,
- the prompt gets the newest LOAD_COUNT summaries plus the not-yet-summarized end of the log
  (at most TAIL_MESSAGES messages / TAIL_CHARS characters), so even a conversation that was cut off
  a minute ago is remembered word for word,
- one catch-up summarizes at most MAX_SESSIONS_PER_RUN sessions and never looks further back than
  BACKFILL_HOURS, so the first run after installing this doesn't summarize months of history.

Facts (memory.json) and notes are separate and untouched by this module.

Settings: JARVIS_CONVO_MEMORY=off disables it; JARVIS_CONVO_MEMORY_LOAD sets how many summaries load.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

DATA = Path(__file__).resolve().parents[1] / "data"
LOG = DATA / "conversation.jsonl"            # written by hud/bus.py
STORE = DATA / "conversation_summaries.json"

GAP_SECONDS = 45 * 60        # this long with nobody talking ends a conversation
MAX_KEPT = 40                # summaries kept on disk (oldest dropped)
SUMMARY_CHARS = 900          # per summary, on disk and in the prompt
TAIL_MESSAGES = 30           # unsummarized messages put in the prompt word for word...
TAIL_CHARS = 5000            # ...within this many characters
TAIL_MESSAGE_CHARS = 400     # each tail message is cut to this
TRANSCRIPT_CHARS = 14000     # transcript sent to the summarizer (keeps the end if longer)
MAX_SESSIONS_PER_RUN = 5
BACKFILL_HOURS = 48
LOG_LINES = 5000             # how far back in the log file to read
QUIT_TIMEOUT = 45.0          # seconds to wait for the summary when quitting
SUMMARY_TIMEOUT = 90.0       # per summary; offline, the Claude CLI retries for minutes instead of failing

SUMMARY_SYSTEM = (
    "You write Jarvis's private memory notes. Jarvis is a voice assistant on the user's Mac. "
    "You get a transcript of one conversation; write the note Jarvis will read next time so it can "
    "pick up where they left off. Plain text only, no markdown."
)

SUMMARY_PROMPT = """Summarize this conversation between the user and Jarvis in at most 110 words, \
as exactly three lines:
Topics: what was discussed, most important first.
Decisions: what was decided, chosen or done (things created, set or changed).
Pending: what Jarvis promised or queued, what the user said they would do, and open questions.
Write "none" for an empty line. Keep names, numbers, dates and times. Skip greetings, small talk, \
and speech-to-text garble that went nowhere. Lines starting with "(Jarvis, on its own)" are \
announcements Jarvis made by itself, such as a briefing.

Transcript ({when}):
{transcript}"""

_lock = threading.Lock()
_last_activity: Optional[float] = None


def enabled() -> bool:
    return os.getenv("JARVIS_CONVO_MEMORY", "on").strip().lower() not in {"off", "0", "false", "no"}


def load_count() -> int:
    try:
        return max(0, min(10, int(os.getenv("JARVIS_CONVO_MEMORY_LOAD", "3"))))
    except ValueError:
        return 3


# ----- storage -----

def load() -> dict:
    try:
        data = json.loads(STORE.read_text())
        if isinstance(data, dict) and isinstance(data.get("summaries"), list):
            data.setdefault("through", 0.0)
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"version": 1, "through": 0.0, "summaries": []}


def _save(state: dict) -> None:
    """Write atomically, so a quit or crash mid-write never leaves a broken file."""
    state["summaries"] = state["summaries"][-MAX_KEPT:]
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_name(STORE.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, STORE)


def read_log() -> List[dict]:
    try:
        lines = LOG.read_text().splitlines()[-LOG_LINES:]
    except (FileNotFoundError, OSError):
        return []
    msgs = []
    for line in lines:
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue  # a half-written last line, say
        if isinstance(m, dict) and isinstance(m.get("text"), str) and isinstance(m.get("ts"), (int, float)):
            msgs.append(m)
    return msgs


# ----- turning the log into sessions -----

# Markers for phrases Jarvis stayed quiet for: not for it ("ignored"), or it was out of Claude usage
# ("limit") or failing ("error"; see limits.py). The overheard phrase before each is dropped too.
SILENT_KINDS = {"ignored", "limit", "error"}


def clean(msgs: List[dict]) -> List[dict]:
    """Drop speech that wasn't meant for Jarvis (and its "stayed quiet" marker) and empty lines."""
    out: List[dict] = []
    for m in msgs:
        if m.get("kind") in SILENT_KINDS:
            if out and out[-1].get("role") == "user":
                out.pop()  # the overheard line that Jarvis stayed quiet for
            continue
        if m.get("text", "").strip():
            out.append(m)
    return out


def split_sessions(msgs: List[dict], gap: float = GAP_SECONDS) -> List[List[dict]]:
    sessions: List[List[dict]] = []
    for m in msgs:
        if sessions and m["ts"] - sessions[-1][-1]["ts"] < gap:
            sessions[-1].append(m)
        else:
            sessions.append([m])
    return sessions


def pending(state: dict, msgs: List[dict], now: float) -> List[dict]:
    """Logged messages not yet covered by a summary (never older than BACKFILL_HOURS)."""
    since = max(float(state.get("through") or 0), now - BACKFILL_HOURS * 3600)
    return [m for m in msgs if m["ts"] > since]


def _line(m: dict, limit: int) -> str:
    text = " ".join(m["text"].split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    if m.get("kind") == "discord":  # a conversation over Discord, from the user's phone
        return f"{'user' if m.get('role') == 'user' else 'jarvis'} (Discord): {text}"
    if m.get("role") == "user":
        return f"user: {text}"
    if m.get("kind") and m.get("kind") not in {""} | SILENT_KINDS:
        return f"(Jarvis, on its own) {text}"
    return f"jarvis: {text}"


def transcript(session: List[dict], limit: int = TRANSCRIPT_CHARS) -> str:
    lines = [_line(m, 600) for m in session]
    out, total = [], 0
    for line in reversed(lines):  # keep the end: that's where the open items are
        if total + len(line) + 1 > limit:
            out.append("[…earlier part of the conversation cut for length…]")
            break
        out.append(line)
        total += len(line) + 1
    return "\n".join(reversed(out))


def when(start: float, end: float) -> str:
    a, b = datetime.fromtimestamp(start), datetime.fromtimestamp(end)
    day = a.strftime("%a %b %-d")
    t = lambda d: d.strftime("%-I:%M %p")  # noqa: E731
    if a.date() != b.date():
        return f"{day}, {t(a)} to {b.strftime('%a %b %-d')}, {t(b)}"
    return f"{day}, {t(a)} to {t(b)}" if t(a) != t(b) else f"{day}, {t(a)}"


# ----- summarizing -----

def claude_summarizer(text: str, span: str, timeout: Optional[float] = None) -> str:
    from .auto import llm  # imported lazily: it pulls in the Agent SDK
    timeout = SUMMARY_TIMEOUT if timeout is None else timeout
    result: dict = {}

    def run() -> None:
        try:
            result["text"] = llm.ask(SUMMARY_PROMPT.format(when=span, transcript=text), system=SUMMARY_SYSTEM,
                                     effort="low", max_turns=2)
        except Exception as e:
            result["error"] = e

    worker = threading.Thread(target=run, name="convo-summary", daemon=True)
    worker.start()
    worker.join(timeout)
    if "error" in result:
        raise result["error"]
    if "text" not in result:
        raise TimeoutError(f"no summary within {timeout:.0f} seconds")
    return result["text"]


def fallback_summary(session: List[dict]) -> str:
    """Used when Claude can't be reached: the user's own words, so the session isn't simply lost."""
    said = " / ".join(" ".join(m["text"].split()) for m in session if m.get("role") == "user")
    room = SUMMARY_CHARS - 80
    if len(said) > room:
        said = "…" + said[-room:].lstrip()  # the end matters most: that's where open items are
    return "Rough note (Claude couldn't be reached to summarize), the user said: " + said


def _fit(text: str, limit: int = SUMMARY_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class EmptySummary(Exception):
    pass


def catch_up(final: bool = False, summarizer: Optional[Callable[[str, str], str]] = None,
             now: Optional[float] = None, wait: bool = True) -> int:
    """Summarize finished sessions that have no summary yet. Returns how many were saved.

    A session is finished once GAP_SECONDS have passed since its last message, or another session
    follows it. With final=True (quit, reset) the current session counts as finished too. With
    wait=False it returns 0 at once if another catch-up is running (that one or the next covers it).
    """
    if not enabled():
        return 0
    if not _lock.acquire(blocking=wait):
        return 0
    try:
        return _catch_up(final, summarizer or claude_summarizer, time.time() if now is None else now)
    finally:
        _lock.release()


def _catch_up(final: bool, summarizer: Callable[[str, str], str], now: float) -> int:
    state = load()
    sessions = split_sessions(clean(pending(state, read_log(), now)))
    if sessions and not final and now - sessions[-1][-1]["ts"] < GAP_SECONDS:
        sessions = sessions[:-1]  # still going
    if not sessions:
        return 0
    skipped, sessions = sessions[:-MAX_SESSIONS_PER_RUN], sessions[-MAX_SESSIONS_PER_RUN:]
    if skipped:
        state["through"] = max(state["through"], skipped[-1][-1]["ts"])
    saved, offline = 0, False
    for s in sessions:
        start, end = s[0]["ts"], s[-1]["ts"]
        if any(m.get("role") == "user" for m in s):  # announcements alone aren't a conversation
            try:
                if offline:  # one failure is enough; don't wait out a timeout for every session
                    raise RuntimeError("Claude unreachable")
                summary, how = summarizer(transcript(s), when(start, end)), "claude"
                if not summary.strip():
                    raise EmptySummary()
            except EmptySummary:
                summary, how = fallback_summary(s), "fallback"
            except Exception:
                summary, how, offline = fallback_summary(s), "fallback", True
            state["summaries"].append({"start": start, "end": end, "messages": len(s),
                                       "summary": _fit(summary), "how": how})
            saved += 1
        state["through"] = max(state["through"], end)
        _save(state)  # after each session, so an interrupted catch-up keeps what it finished
    return saved


def catch_up_in_background(final: bool = False) -> Optional[threading.Thread]:
    """Summarize in a daemon thread. Final catch-ups (quit, reset) wait their turn; others skip if busy."""
    if not enabled():
        return None

    def run() -> None:
        try:
            catch_up(final=final, wait=final)
        except Exception:
            pass  # memory is best-effort; never take Jarvis down over it

    t = threading.Thread(target=run, name="convo-memory", daemon=True)
    t.start()
    return t


def save_on_quit() -> Optional[threading.Thread]:
    """Start summarizing the conversation that's ending. Join the returned thread (QUIT_TIMEOUT) to wait."""
    return catch_up_in_background(final=True)


def touch(now: Optional[float] = None) -> bool:
    """Call when the user says something. After a long quiet gap, summarize the previous session."""
    global _last_activity
    now = time.time() if now is None else now
    previous, _last_activity = _last_activity, now
    if previous is not None and now - previous >= GAP_SECONDS:
        catch_up_in_background()
        return True
    return False


def start() -> None:
    """On startup: note when we last talked, and summarize anything left over from last time."""
    global _last_activity
    msgs = read_log()
    _last_activity = msgs[-1]["ts"] if msgs else None
    catch_up_in_background(final=True)  # Jarvis wasn't running, so whatever's in the log has ended


# ----- the prompt block -----

def prompt_block(now: Optional[float] = None, count: Optional[int] = None) -> str:
    """Recent summaries plus the unsummarized end of the log, for the system prompt ("" if none)."""
    if not enabled():
        return ""
    now = time.time() if now is None else now
    count = load_count() if count is None else count
    state = load()
    parts = []
    recent = state["summaries"][-count:] if count else []
    if recent:
        lines = [f"- {when(s['start'], s['end'])}: {_fit(s['summary'])}".replace("\n", " ") for s in recent]
        parts.append("Notes from your recent conversations with the user, oldest first. Use them to pick up "
                     "where you left off and to follow through on pending items, but don't recite them "
                     "unprompted:\n" + "\n".join(lines))
    tail = clean(pending(state, read_log(), now))[-TAIL_MESSAGES:]
    lines, total = [], 0
    for m in reversed(tail):
        line = _line(m, TAIL_MESSAGE_CHARS)
        if total + len(line) + 1 > TAIL_CHARS:
            break
        lines.append(line)
        total += len(line) + 1
    if lines:
        span = when(tail[-len(lines)]["ts"], tail[-1]["ts"])
        parts.append(f"The latest conversation ({span}) has no note yet, so here is its end word for word. "
                     "You were restarted since, so treat it as context, not as something to answer:\n"
                     + "\n".join(reversed(lines)))
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def search(text: str, limit: int = 8) -> str:
    """Saved summaries containing `text` (all of them if empty), newest first."""
    hits = [s for s in reversed(load()["summaries"]) if text.lower() in s["summary"].lower()][:limit]
    return "\n".join(f"{when(s['start'], s['end'])}: {s['summary']}" for s in hits) or "No matching conversations."
