"""Runs the automations in the background while Jarvis is open."""
from __future__ import annotations

import threading
import time
from datetime import datetime

from .. import limits
from ..hud import bus
from . import jobs, presence, store
from .nightshift import announce, night, publish_status

TICK = 20  # seconds


def _quiet() -> bool:
    return presence.in_window(store.settings()["night_window"])


def _safe(name: str, fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        bus.tool("automation_error", {"job": name, "error": str(e)[:300]})
        return None


def task_fingerprint(tasks: list[dict]) -> list[str]:
    """Identify the set of open night tasks (ids only, so a run updating a task's note doesn't count as new)."""
    return sorted(t["id"] for t in tasks if t["status"] == "open")


def should_start_for_tasks(fingerprint: list[str], last_fingerprint, ended_at, idle: float,
                           now: float, retry_hours: float) -> bool:
    """Should an "away with tasks queued" night shift start again?

    Without this, a task left open because it's waiting on the user (e.g. "record the clips first")
    restarted night shift on every tick after each run ended, so it re-ran the same check every
    minute or two all evening. Start again only if something could have changed:
    - the open tasks are different (a task was added, re-opened, or finished),
    - the user was at the Mac after the last run ended (they may have done the thing it was waiting on),
    - or retry_hours have passed since the last run ended.
    """
    if not fingerprint:
        return False
    if ended_at is None or last_fingerprint is None:
        return True
    if list(fingerprint) != list(last_fingerprint):
        return True
    since_end = now - ended_at
    if idle < since_end:  # there was keyboard/mouse/voice activity after the last run ended
        return True
    return since_end >= retry_hours * 3600


def tick(now: datetime) -> None:
    s = store.settings()

    for line in _safe("alerts", jobs.check_alerts, now) or []:
        announce(line, quiet=_quiet())

    if _safe("briefing check", jobs.briefing_due, now):
        text = _safe("briefing", jobs.run_briefing, now)
        if text:
            announce(text)

    if s["email_watch_enabled"] and jobs.gmail_ready():
        last = store.state("email_checked_at", 0)
        if now.timestamp() - last >= s["email_interval_minutes"] * 60:
            store.set_state("email_checked_at", now.timestamp())
            for line in _safe("email watch", jobs.check_email) or []:
                announce(line, quiet=_quiet())

    for r in _safe("routines", jobs.due_routines, now) or []:
        text = _safe(f"routine {r['id']}", jobs.run_routine, r, now)
        if text:
            announce(text, quiet=_quiet())

    # ----- night shift: start when you're away, stop when you're back -----
    # (not while out of Claude usage: it would fail at once and use up tonight's start; see limits.py)
    if s["night_shift_enabled"] and not night.active and not limits.paused():
        fingerprint = task_fingerprint(store.load()["night_tasks"])
        idle = presence.idle_seconds()
        tonight = now.date().isoformat() if now.hour >= 12 else datetime.fromtimestamp(now.timestamp() - 86400).date().isoformat()
        if _quiet() and idle > 600 and store.state("night_started_for") != tonight:
            store.set_state("night_started_for", tonight)
            store.set_state("night_task_fingerprint", fingerprint)
            night.start("overnight window, user away")
        elif idle > s["away_minutes"] * 60 and should_start_for_tasks(
                fingerprint, store.state("night_task_fingerprint"), store.state("night_ended_at"),
                idle, now.timestamp(), s["night_retry_hours"]):
            store.set_state("night_task_fingerprint", fingerprint)
            night.start(f"user away for {int(idle // 60)} minutes with tasks queued")
    elif night.active and time.time() - night.started_at > 900 and presence.present(60):
        night.stop("user is back")


def _loop() -> None:
    publish_status()
    while True:
        tick(datetime.now())
        time.sleep(TICK)


def start() -> None:
    threading.Thread(target=_loop, name="automation", daemon=True).start()
