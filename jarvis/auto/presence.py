"""Is the user around? Keyboard/mouse idle time from macOS, plus the last time they talked to Jarvis."""
from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime, time as dtime

_last_interaction = time.time()


def touch() -> None:
    """Call whenever the user talks or types to Jarvis."""
    global _last_interaction
    _last_interaction = time.time()


def hid_idle_seconds() -> float:
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r'"HIDIdleTime" = (\d+)', out)
        return int(m.group(1)) / 1e9 if m else 0.0
    except Exception:
        return 0.0


def idle_seconds() -> float:
    return min(hid_idle_seconds(), time.time() - _last_interaction)


def present(within: float = 120) -> bool:
    return idle_seconds() < within


def parse_window(window: str):
    a, b = window.split("-")
    return dtime.fromisoformat(a.strip()), dtime.fromisoformat(b.strip())


def in_window(window: str, now: datetime | None = None) -> bool:
    """True if now is inside a window like '23:00-06:30' (may cross midnight)."""
    try:
        start, end = parse_window(window)
    except ValueError:
        return False
    t = (now or datetime.now()).time()
    return start <= t < end if start <= end else (t >= start or t < end)
