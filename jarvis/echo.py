"""Echo-cancelled microphone: hear the user, not whatever the Mac is playing.

`SystemAudioAEC` runs the jarvis-audio helper (mic + a tap on all system output, see
native/jarvis_audio.swift) and the numpy echo canceller (aec.py) in a background thread. It runs
the whole time voice input is on, so the canceller keeps learning the room even while Jarvis is
talking or thinking; listeners subscribe to get cleaned 80 ms blocks.

If the helper can't start (no Xcode tools, permission denied, an old macOS), `start()` returns
False with `error` set, and the caller falls back to the plain microphone.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from contextlib import contextmanager
from typing import Iterator, List, Optional

import numpy as np

from .aec import EchoCanceller

RATE = 16000
BLOCK = 1280  # 80 ms, same as voice.py


class SystemAudioAEC:
    def __init__(self, suppress: bool = True):
        self.suppress = suppress
        self.aec = EchoCanceller(rate=RATE, suppress=suppress)
        self.proc: Optional[subprocess.Popen] = None
        self.error = ""
        self.warnings: List[str] = []
        self.info: dict = {}
        self.running = False
        self._listeners: List["queue.Queue"] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._started = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_block_at = 0.0

    # ------------------------------------------------------------------ control
    def start(self, timeout: float = 30) -> bool:
        if self.running:
            return True
        try:
            from . import native
            self.binary = native.build()
        except Exception as e:
            self.error = str(e)
            return False
        self._stop.clear()
        self._started.clear()
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="echo-cancel", daemon=True)
        self._thread.start()
        # The first start may wait on macOS's permission dialog for system audio.
        if not self._started.wait(timeout):
            self.error = self.error or "The audio helper didn't start in time."
            self.stop()
            return False
        deadline = time.time() + 3
        while self.running and not self.last_block_at and time.time() < deadline:
            time.sleep(0.05)
        if self.running and not self.last_block_at:
            self.error = "The audio helper started but no audio arrived (is microphone access allowed for Terminal?)."
            self.stop()
            return False
        return self.running

    def stop(self) -> None:
        self._stop.set()
        self.running = False
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()

    @property
    def healthy(self) -> bool:
        """Running, and audio arrived recently."""
        return self.running and time.time() - self.last_block_at < 2.0

    @contextmanager
    def subscribe(self, raw: bool = False) -> Iterator["queue.Queue"]:
        """Yields a queue of cleaned float32 blocks (or (mic, ref, cleaned) tuples if raw=True)."""
        q: "queue.Queue" = queue.Queue(maxsize=400)
        q.raw = raw  # type: ignore[attr-defined]
        with self._lock:
            self._listeners.append(q)
        try:
            yield q
        finally:
            with self._lock:
                self._listeners.remove(q)

    # ------------------------------------------------------------------ worker
    def _spawn(self) -> subprocess.Popen:
        p = subprocess.Popen([str(self.binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._read_status, args=(p,), daemon=True).start()
        return p

    def _read_status(self, p: subprocess.Popen) -> None:
        for line in p.stderr:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            ev = msg.get("event")
            if ev == "started":
                self.info = msg
                self.running = True
                self._started.set()
            elif ev == "error":
                self.error = msg.get("message", "audio helper error")
                self._started.set()
            elif ev == "warning":
                self.warnings.append(msg.get("message", ""))
                print(f"\033[33m{msg.get('message')}\033[0m", flush=True)

    def _run(self) -> None:
        nbytes = BLOCK * 2 * 4
        restarts = 0
        while not self._stop.is_set():
            self.proc = p = self._spawn()
            while not self._stop.is_set():
                data = _read_exactly(p.stdout, nbytes)
                if data is None:
                    break
                restarts = 0
                pair = np.frombuffer(data, dtype=np.float32).reshape(-1, 2)
                mic, ref = pair[:, 0], pair[:, 1]
                out = self.aec.process(mic, ref)
                self.last_block_at = time.time()
                self._deliver(mic, ref, out)
            code = p.wait()
            if self._stop.is_set():
                break
            if code == 3 and restarts < 5:  # the default mic or speakers changed: rebuild on the new ones
                restarts += 1
                self.aec = EchoCanceller(rate=RATE, suppress=self.suppress)
                time.sleep(0.5)
                continue
            self.error = self.error or f"The audio helper stopped (exit code {code})."
            break
        self.running = False
        self._started.set()

    def _deliver(self, mic: np.ndarray, ref: np.ndarray, out: np.ndarray) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            item = (mic.copy(), ref.copy(), out) if getattr(q, "raw", False) else out
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

    def stats(self) -> dict:
        s = dict(self.aec.stats)
        to_db = lambda p: round(10 * np.log10(max(p, 1e-12)), 1)  # noqa: E731
        return {"mic_db": to_db(s["mic"]), "ref_db": to_db(s["ref"]), "out_db": to_db(s["out"]),
                "linear_erle_db": round(s["erle_db"], 1), "delay_ms": round(s["delay_ms"]),
                "residual_leak": round(s["leak"], 3), "mic_device": self.info.get("mic", "?"),
                "output_device": self.info.get("output", "?")}


def _read_exactly(f, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)
