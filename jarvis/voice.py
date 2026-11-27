"""Ears and mouth: mic capture with silence detection, local Whisper STT, macOS `say` TTS, optional wake word."""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

from .hud import bus

RATE = 16000
BLOCK = 1280  # 80 ms, also the frame size openWakeWord expects


class Ears:
    def __init__(self, model_size: str = "base.en"):
        from faster_whisper import WhisperModel  # slow import, so it lives here

        print(f"Loading speech model ({model_size})…", flush=True)
        self.model = WhisperModel(model_size, device="cpu", compute_type="int8")
        self.wake = None

    # ---------- wake word ----------
    def enable_wake_word(self, threshold: float = 0.5) -> None:
        import openwakeword
        from openwakeword.model import Model

        openwakeword.utils.download_models(["hey_jarvis"])
        self.wake = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        self.wake_threshold = threshold

    def wait_for_wake_word(self, stop: Optional[Callable[[], bool]] = None) -> bool:
        """Block until "Hey Jarvis". Returns False if `stop()` said to give up first."""
        q: "queue.Queue[np.ndarray]" = queue.Queue()
        with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK,
                            callback=lambda d, *_: q.put(d[:, 0].copy())):
            while True:
                if stop and stop():
                    return False
                scores = self.wake.predict(q.get())
                if max(scores.values()) >= self.wake_threshold:
                    self.wake.reset()
                    return True

    # ---------- recording ----------
    def record(self, max_seconds: float = 30, silence_seconds: float = 1.2,
               start_timeout: Optional[float] = None,
               stop: Optional[Callable[[], bool]] = None) -> Optional[np.ndarray]:
        """Record until the speaker pauses. Returns float32 mono audio (empty if nobody spoke
        before start_timeout), or None if `stop()` returned True before speech began."""
        q: "queue.Queue[np.ndarray]" = queue.Queue()
        frames, started, quiet_for, t0 = [], False, 0.0, time.time()
        block_s = BLOCK / RATE
        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                            callback=lambda d, *_: q.put(d[:, 0].copy())):
            # ~0.4 s to learn the room's noise floor
            floor = np.median([_rms(q.get()) for _ in range(5)])
            threshold = max(0.01, floor * 3)
            while True:
                if not started and stop and stop():
                    return None
                chunk = q.get()
                level = _rms(chunk)
                bus.level(level / (threshold * 6))
                loud = level > threshold
                if started:
                    frames.append(chunk)
                    quiet_for = 0.0 if loud else quiet_for + block_s
                    if quiet_for >= silence_seconds or len(frames) * block_s >= max_seconds:
                        break
                elif loud:
                    started = True
                    frames.append(chunk)
                elif start_timeout is not None and time.time() - t0 > start_timeout:
                    break
        return np.concatenate(frames) if frames else np.zeros(0, dtype=np.float32)

    def transcribe(self, audio: np.ndarray) -> str:
        if audio.size < RATE * 0.3:
            return ""
        segments, _ = self.model.transcribe(audio, language="en", beam_size=1, vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()



def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)))) if x.size else 0.0


class Mouth:
    def __init__(self, voice: str = "Daniel", rate: int = 185, enabled: bool = True):
        self.voice, self.rate, self.enabled = voice, rate, enabled

    def say(self, text: str) -> None:
        if not self.enabled or not text:
            return
        clean = re.sub(r"[*_`#>]|\[(.*?)\]\(.*?\)", r"\1", text)  # strip stray markdown
        with _speaking:  # never two voices at once
            previous = bus.state
            bus.set_state("speaking")
            try:
                subprocess.run(["say", "-v", self.voice, "-r", str(self.rate), clean], check=False)
            except KeyboardInterrupt:
                subprocess.run(["killall", "say"], capture_output=True)
            finally:
                bus.set_state(previous if previous != "speaking" else "idle")


_speaking = threading.Lock()


def chime() -> None:
    """Short 'I'm listening' sound."""
    if os.path.exists("/System/Library/Sounds/Tink.aiff"):
        subprocess.Popen(["afplay", "/System/Library/Sounds/Tink.aiff"])
