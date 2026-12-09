"""Strict addressing: only pass on spoken phrases that say "Jarvis". OFF BY DEFAULT.

JARVIS_ADDRESS (in .env) picks the mode:
  off    every phrase the mic catches goes to Claude, which answers or decides it wasn't for Jarvis (QUIET).
         This is today's behaviour.
  name   a spoken phrase must contain "Jarvis" (or a close mishearing like "Jervis", or "Travis/drivers/
         Jonas/service" as the first word). Anything else is dropped on the Mac, before Claude sees it, which
         cuts out TV, music and side conversations, and saves a Claude call each time.
         Exception, so a conversation still flows: for JARVIS_FOLLOWUP_SECONDS (default 20) after Jarvis
         finishes speaking, and after a phrase that did say "Jarvis", you can answer without the name
         ("yeah", "go ahead"). Claude still decides QUIET for those, as it does today.

Only voice is filtered. Typed, HUD and Discord requests always go through. Spoken approvals (yes/no) have
their own listener and aren't affected. It stacks with the identity gate (JARVIS_GATE): with both on, a phrase
must say "Jarvis" AND come from an enrolled voice/face. It's skipped with --wake, which already needs
"Hey Jarvis" before every request.

Unlike --wake (openWakeWord, which listens for the sound "Hey Jarvis"), this works on the transcript, so the
name can be anywhere: "What's the weather, Jarvis?" counts. The cost is that every phrase is still transcribed
locally, as it is today.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

MODES = ("off", "name")
DEFAULT_FOLLOWUP = 20.0

# Spellings that are only ever the name, so they count anywhere in the phrase.
_NAME_ANYWHERE = re.compile(
    r"\b(?:jarvis(?:'s)?|jervis|javis|jarvas|jarves|garvis|harvis|charvis|drabish)\b", re.I)
# Common words Whisper also produces for "Jarvis". They only count as the first word (after an optional
# "hey/ok/yo"), where "Drivers, what time is it" is far more likely than a real sentence starting that way.
_NAME_FIRST = re.compile(
    r"^\W*(?:(?:hey|hi|okay|ok|yo|oi)[\s,]+)?(?:travis|drivers?|jonas|service|nervous|jarvie)\b", re.I)


def mode_from_env() -> str:
    m = os.getenv("JARVIS_ADDRESS", "off").strip().lower()
    return m if m in MODES else "off"


def followup_from_env() -> float:
    try:
        return max(0.0, float(os.getenv("JARVIS_FOLLOWUP_SECONDS", DEFAULT_FOLLOWUP)))
    except ValueError:
        return DEFAULT_FOLLOWUP


def says_name(text: str) -> bool:
    """True if the phrase addresses Jarvis by name (allowing for the usual mishearings)."""
    if not text:
        return False
    return bool(_NAME_ANYWHERE.search(text) or _NAME_FIRST.search(text))


@dataclass
class Verdict:
    allow: bool
    reason: str  # "off", "name", "follow-up", "no name"

    def describe(self) -> str:
        return {"no name": 'didn\'t say "Jarvis"', "follow-up": "follow-up to Jarvis",
                "name": 'said "Jarvis"', "off": "filter off"}.get(self.reason, self.reason)


class Addressing:
    """Decides whether a heard phrase is passed on. Thread-safe; `clock` is injectable for tests."""

    def __init__(self, mode: Optional[str] = None, followup: Optional[float] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.mode = mode if mode in MODES else mode_from_env()
        self.followup = followup_from_env() if followup is None else max(0.0, followup)
        self.clock = clock
        self._open_until = float("-inf")
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    def open_window(self) -> None:
        """Jarvis just spoke (a reply or an announcement): let the next phrases through without the name."""
        with self._lock:
            self._open_until = self.clock() + self.followup

    def close_window(self) -> None:
        with self._lock:
            self._open_until = float("-inf")

    def in_followup(self) -> bool:
        with self._lock:
            return self.clock() < self._open_until

    def check(self, text: str) -> Verdict:
        """Should this spoken phrase go to Claude? Saying the name also (re)opens the follow-up window,
        so a request split over two phrases ("Jarvis..." pause "...what's the weather") still works."""
        if not self.enabled:
            return Verdict(True, "off")
        if says_name(text):
            self.open_window()
            return Verdict(True, "name")
        if self.in_followup():
            return Verdict(True, "follow-up")
        return Verdict(False, "no name")


_current: Optional[Addressing] = None


def get() -> Addressing:
    """The process-wide filter, built from .env on first use."""
    global _current
    if _current is None:
        _current = Addressing()
    return _current


def reset_for_tests(a: Optional[Addressing] = None) -> None:
    global _current
    _current = a
