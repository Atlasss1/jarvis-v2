"""Runs the automations in the background while Jarvis is open."""
from __future__ import annotations

import threading
import time
from datetime import datetime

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
    if s["night_shift_enabled"] and not night.active:
        open_tasks = any(t["status"] == "open" for t in store.load()["night_tasks"])
        idle = presence.idle_seconds()
        tonight = now.date().isoformat() if now.hour >= 12 else datetime.fromtimestamp(now.timestamp() - 86400).date().isoformat()
        if _quiet() and idle > 600 and store.state("night_started_for") != tonight:
            store.set_state("night_started_for", tonight)
            night.start("overnight window, user away")
        elif open_tasks and idle > s["away_minutes"] * 60:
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
