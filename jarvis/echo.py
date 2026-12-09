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
WARMUP_S = 3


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
        self.last_restart_at = 0.0   # when the helper last restarted (device change); tts.py logs it
        self.restarts = 0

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
        with p.stderr:
            self._read_status_lines(p)

    def _read_status_lines(self, p: subprocess.Popen) -> None:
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
                _log_event("aec_warning", msg.get("message", ""))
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
            for f in (p.stdin, p.stdout):  # stderr is closed by _read_status when it hits EOF
                try:
                    f.close()
                except OSError:
                    pass
            if self._stop.is_set():
                break
            if code == 3 and restarts < 5:  # the default mic or speakers changed: rebuild on the new ones
                restarts += 1
                self.restarts += 1
                self.last_restart_at = time.time()
                print(f"\033[2m(echo cancellation: audio devices changed, restarting the helper)\033[0m", flush=True)
                _log_event("aec_restart", "default mic or speakers changed")
                self.aec = EchoCanceller(rate=RATE, suppress=self.suppress)
                time.sleep(0.5)
                continue
            self.error = self.error or f"The audio helper stopped (exit code {code})."
            _log_event("aec_stopped", self.error)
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


def _log_event(event: str, detail: str = "") -> None:
    """Note audio-device events in data/speech.jsonl, so a cut-out can be matched to them later."""
    try:
        from .tts import SpeechLog
        SpeechLog().write({"kind": "event", "event": event, "detail": detail[:200]})
    except Exception:
        pass


def enabled_in_env() -> bool:
    import os
    return os.getenv("JARVIS_ECHO_CANCEL", "off").strip().lower() in {"on", "1", "true", "yes"}


def _write_wav(path, x: np.ndarray) -> None:
    import wave
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)


def echo_test(seconds: float = 20, whisper: str = "base.en", out_dir=None) -> str:
    """For `python -m jarvis --echo-test`: record mic + system audio for a while (play music and talk
    over it), then compare the raw mic with the echo-cancelled result. Saves WAVs so you can listen."""
    from pathlib import Path

    from .tools.memory import DATA
    folder = Path(out_dir or Path(DATA) / "echo-test")
    folder.mkdir(parents=True, exist_ok=True)

    echo = SystemAudioAEC()
    print("Starting the audio helper (the first time macOS asks about microphone and system audio access)…", flush=True)
    if not echo.start(timeout=120):
        return f"Couldn't start echo cancellation: {echo.error}"
    print(f"Mic: {echo.info.get('mic')}, speakers: {echo.info.get('output')}.", flush=True)
    print(f"Recording {seconds:.0f} s. Have music (Spotify/YouTube) playing out loud from the Mac, and after a few "
          "seconds say something like \"Hey Jarvis, what's the weather tomorrow?\"", flush=True)
    mic, ref, out = [], [], []
    t0 = time.time()
    next_print = 2.0
    with echo.subscribe(raw=True) as q:
        while time.time() - t0 < seconds:
            try:
                m, r, o = q.get(timeout=2)
            except queue.Empty:
                if not echo.healthy:
                    echo.stop()
                    return f"The audio helper stopped: {echo.error or 'no audio'}"
                continue
            mic.append(m), ref.append(r), out.append(o)
            if time.time() - t0 >= next_print:
                s = echo.stats()
                print(f"  {next_print:4.0f}s  mic {s['mic_db']:6.1f} dB   playing {s['ref_db']:6.1f} dB   "
                      f"cleaned {s['out_db']:6.1f} dB   delay {s['delay_ms']} ms", flush=True)
                next_print += 2.0
    stats = echo.stats()
    warnings = list(echo.warnings)
    echo.stop()
    mic_a, ref_a, out_a = (np.concatenate(x) if x else np.zeros(0, np.float32) for x in (mic, ref, out))
    for name, x in (("mic", mic_a), ("playing", ref_a), ("cleaned", out_a)):
        _write_wav(folder / f"{name}.wav", x)

    lines = [f"Saved {folder}/mic.wav (raw microphone), playing.wav (what the Mac played) and cleaned.wav.",
             f"Listen with:  afplay {folder}/mic.wav ; afplay {folder}/cleaned.wav"]
    db = lambda x: 10 * np.log10(np.mean(np.square(x)) + 1e-12) if x.size else -120.0  # noqa: E731
    lines.append(f"Levels over the whole test: mic {db(mic_a):.1f} dB, cleaned {db(out_a):.1f} dB "
                 f"(the Mac was playing at {db(ref_a):.1f} dB). Delay {stats['delay_ms']} ms.")
    if db(ref_a) < -60:
        lines.append("The Mac's audio came through silent, so there was nothing to cancel. Check System Settings › "
                     "Privacy & Security › Screen & System Audio Recording (System Audio Recording Only) for Terminal.")
    lines += [f"Warning: {w}" for w in warnings]

    # The canceller needs a couple of seconds of sound to learn the room; compare what comes after that.
    skip = WARMUP_S * RATE if len(mic_a) > 2 * WARMUP_S * RATE else 0
    mic_c, out_c = mic_a[skip:], out_a[skip:]
    if skip:
        lines.append(f"(The comparisons below leave out the first {WARMUP_S} s, while the canceller learns the room.)")
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(whisper, device="cpu", compute_type="int8")
        for name, x in (("Raw mic heard", mic_c), ("Cleaned heard", out_c)):
            segs, _ = model.transcribe(x.astype(np.float32), language="en", beam_size=1, vad_filter=True)
            lines.append(f"{name}: {' '.join(s.text.strip() for s in segs).strip()!r}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"(Skipped the Whisper comparison: {e})")

    try:
        import openwakeword
        from openwakeword.model import Model
        openwakeword.utils.download_models(["hey_jarvis"])
        for name, x in (("raw mic", mic_c), ("cleaned", out_c)):
            ww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
            pcm = np.clip(x * 32768.0, -32768, 32767).astype(np.int16)
            best = max((max(ww.predict(pcm[i:i + BLOCK]).values())
                        for i in range(0, len(pcm) - BLOCK + 1, BLOCK)), default=0.0)
            lines.append(f"\"Hey Jarvis\" score, {name}: {best:.2f} (fires at 0.50)")
    except Exception as e:  # noqa: BLE001
        lines.append(f"(Skipped the wake word check: {e})")
    return "\n".join(lines)


def _read_exactly(f, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)
