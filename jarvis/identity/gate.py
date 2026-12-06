"""The identity gate: should Jarvis answer this voice request?

JARVIS_GATE (in .env) picks the mode. OFF BY DEFAULT.
  off     answer anyone (today's behaviour)
  voice   the speaker's voiceprint must match someone enrolled
  face    an enrolled face must be in front of the webcam
  either  voice OR face is enough (talk from the kitchen, or mumble at the desk)
  both    voice AND face (strictest; only works at the desk)

Only spoken requests are gated. Typed, HUD and Discord requests aren't (they're already you).
Voice and face checks run at the same time as speech-to-text, so the added delay is roughly
max(0, check time - transcription time): a few ms for the voiceprint, ~1 s for a fresh camera check.
Short utterances ("yes", "stop") carry too little voice to judge, so they pass if an enrolled
voice/face was accepted in the last JARVIS_GATE_STICKY seconds (default 60) and are scored otherwise.
Each decision is appended to data/gate.jsonl (names and scores only, never audio or pictures).
"""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import numpy as np

from . import voiceprint
from .voiceprint import DATA

MODES = ("off", "voice", "face", "either", "both")
LOG = DATA / "gate.jsonl"


def mode_from_env() -> str:
    m = os.getenv("JARVIS_GATE", "off").strip().lower()
    return m if m in MODES else "off"


@dataclass
class Decision:
    allow: bool
    mode: str
    who: Optional[str] = None
    reasons: List[str] = field(default_factory=list)
    seconds: float = 0.0

    def describe(self) -> str:
        return "; ".join(self.reasons) or ("gate off" if self.mode == "off" else "")


class Gate:
    def __init__(self, mode: Optional[str] = None, voice_check: Optional[Callable] = None,
                 face_check: Optional[Callable] = None, sticky: Optional[float] = None,
                 clock: Callable[[], float] = time.time, log: bool = True):
        self.mode = mode if mode in MODES else mode_from_env()
        self._voice = voice_check
        self._face = face_check
        self.sticky = float(os.getenv("JARVIS_GATE_STICKY", "60")) if sticky is None else sticky
        self.clock = clock
        self.log = log
        self.last_accept = 0.0
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gate")
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    def _voice_check(self):
        if self._voice is None:
            store = voiceprint.VoiceprintStore()
            self._voice = lambda audio: voiceprint.verify(audio, store)
        return self._voice

    def _face_check(self):
        if self._face is None:
            from .face import FaceChecker
            self._face = FaceChecker().check
        return self._face

    def start(self, audio: np.ndarray):
        """Begin checking in the background (call before transcribing); .result() gives the Decision."""
        return self._pool.submit(self.decide, audio)

    def decide(self, audio: np.ndarray) -> Decision:
        t0 = time.perf_counter()
        if self.mode == "off":
            return Decision(True, "off")
        need_voice = self.mode in ("voice", "either", "both")
        need_face = self.mode in ("face", "either", "both")
        face_future = self._pool.submit(self._face_check()) if need_face else None
        v = self._voice_check()(audio) if need_voice else None
        f = face_future.result() if face_future else None

        recent = self.clock() - self.last_accept < self.sticky
        reasons, who = [], None
        voice_ok = face_ok = False
        if v is not None:
            reasons.append(v.describe())
            voice_ok = v.ok
            if v.short and not v.ok and recent:
                voice_ok = True
                reasons.append("short reply right after an accepted request")
            who = v.name if voice_ok else who
        if f is not None:
            reasons.append(f.describe())
            face_ok = f.ok
            who = who or (f.name if face_ok else None)
        allow = {"voice": voice_ok, "face": face_ok, "either": voice_ok or face_ok,
                 "both": voice_ok and face_ok}[self.mode]
        d = Decision(allow, self.mode, who if allow else None, reasons, time.perf_counter() - t0)
        if allow:
            self.last_accept = self.clock()
        self._write(d, v, f)
        return d

    def _write(self, d: Decision, v, f) -> None:
        if not self.log:
            return
        row = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": d.mode, "allow": d.allow, "who": d.who,
               "ms": round(d.seconds * 1000)}
        if v is not None:
            row["voice"] = {"best": v.name, "score": v.score, "threshold": v.threshold, "short": v.short,
                            "backend": v.backend}
        if f is not None:
            row["face"] = {"best": f.name, "score": f.score, "threshold": f.threshold, "cached": f.cached}
        try:
            with self._lock, open(LOG, "a") as fh:
                fh.write(json.dumps(row) + "\n")
        except OSError:
            pass


_gate: Optional[Gate] = None


def get() -> Gate:
    global _gate
    if _gate is None:
        _gate = Gate()
    return _gate
