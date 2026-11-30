"""Automation settings and bookkeeping, saved in data/automation.json."""
from __future__ import annotations

import json
import threading
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "data"
FILE = DATA / "automation.json"
_lock = threading.RLock()

DEFAULTS = {
    "settings": {
        "briefing_enabled": True,
        "briefing_time": "07:30",          # spoken the first time you're at the Mac after this, before noon
        "alerts_enabled": True,
        "alert_minutes": 10,               # heads-up this long before calendar events
        "email_watch_enabled": True,       # only runs once Gmail is set up in .env
        "email_interval_minutes": 5,
        "night_shift_enabled": True,
        "night_window": "23:00-06:30",     # night shift runs here; announcements stay quiet
        "away_minutes": 45,                # also start night shift after this long away, if tasks are queued
        "night_retry_hours": 4,            # same open tasks, user hasn't been back: wait this long before rerunning
    },
    "routines": [],       # {"id", "days": [...], "time": "HH:MM", "prompt", "enabled", "last_run"}
    "night_tasks": [],    # {"id", "task", "status": open|done|blocked, "note", "added"}
    "state": {},          # bookkeeping: last briefing date, alerted items, last email uid, night reports
}


def load() -> dict:
    with _lock:
        try:
            data = json.loads(FILE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        for k, v in DEFAULTS.items():
            data.setdefault(k, json.loads(json.dumps(v)))
        for k, v in DEFAULTS["settings"].items():
            data["settings"].setdefault(k, v)
        return data


def save(data: dict) -> None:
    with _lock:
        DATA.mkdir(exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(FILE)


def update(fn):
    """Load, let fn modify the dict, save. Returns fn's result."""
    with _lock:
        data = load()
        result = fn(data)
        save(data)
        return result


def settings() -> dict:
    return load()["settings"]


def state(key: str, default=None):
    return load()["state"].get(key, default)


def set_state(key: str, value) -> None:
    update(lambda d: d["state"].__setitem__(key, value))
