"""Ears and mouth: mic capture with silence detection, local Whisper STT, macOS `say` TTS, optional wake word."""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

import numpy as np
import sounddevice as sd

from .hud import bus

RATE = 16000
BLOCK = 1280  # 80 ms, also the frame size openWakeWord expects

current: Optional["Ears"] = None  # the running Ears, so tools can toggle echo cancellation


MLX_MODELS = {  # short names for JARVIS_STT_BACKEND=mlx; any mlx-community repo name also works
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "turbo": "mlx-community/whisper-large-v3-turbo",
}


class Ears:
    def __init__(self, model_size: str = "base.en", aec: bool = False):
        """Speech-to-text settings (all optional, see docs/GUIDE.md › Speech recognition):
        JARVIS_WHISPER (model), JARVIS_STT_BACKEND (faster-whisper | mlx), JARVIS_STT_DEVICE (cpu | mps),
        JARVIS_STT_BEAM (default 5), JARVIS_STT_PROMPT / JARVIS_STT_VOCAB, JARVIS_STT_FIXES."""
        from . import stt

        global current
        self.prompt = stt.build_prompt()
        self.beam = max(1, int(os.getenv("JARVIS_STT_BEAM", "5") or 5))
        self.backend = os.getenv("JARVIS_STT_BACKEND", "faster-whisper").strip().lower()
        self.model_name = model_size
        if self.backend == "mlx" and not self._load_mlx(model_size):
            self.backend = "faster-whisper"
            model_size = "base.en" if "/" in model_size or model_size in MLX_MODELS else model_size
            self.model_name = model_size
        if self.backend != "mlx":
            self.backend = "faster-whisper"
            self._load_faster_whisper(model_size, os.getenv("JARVIS_STT_DEVICE", "cpu").strip().lower())
        print(f"Speech: {self.describe()}", flush=True)
        self.wake = None
        self.echo = None  # SystemAudioAEC while echo cancellation is on
        current = self
        if aec:
            print(self.set_echo_cancellation(True), flush=True)

    # ---------- speech model ----------
    def _load_faster_whisper(self, model_size: str, device: str) -> None:
        from faster_whisper import WhisperModel  # slow import, so it lives here

        print(f"Loading speech model ({model_size})…", flush=True)
        self.device = "cpu"
        if device == "mps":  # CTranslate2's experimental Apple GPU backend; fall back quietly if it's missing
            try:
                self.model = WhisperModel(model_size, device="mps", compute_type="default")
                self.device = "mps"
                return
            except Exception as e:
                print(f"Apple GPU (mps) speech isn't available ({e}); using the CPU.", flush=True)
        self.model = WhisperModel(model_size, device="cpu", compute_type="int8")

    def _load_mlx(self, model_size: str) -> bool:
        """MLX Whisper on the Apple GPU. Needs `pip install mlx-whisper`; downloads the model on first use."""
        try:
            import mlx_whisper
        except Exception as e:
            print(f"JARVIS_STT_BACKEND=mlx, but mlx-whisper isn't usable ({e}). "
                  f"Install it with: .venv/bin/pip install mlx-whisper. Using faster-whisper for now.", flush=True)
            return False
        repo = MLX_MODELS.get(model_size, model_size)
        if "/" not in repo:
            repo = MLX_MODELS["turbo"]
        print(f"Loading speech model ({repo}, MLX)…", flush=True)
        try:  # warm up so the first real request isn't slow (loads weights and compiles kernels)
            mlx_whisper.transcribe(np.zeros(RATE, dtype=np.float32), path_or_hf_repo=repo, language="en")
        except Exception as e:
            print(f"MLX Whisper couldn't load {repo} ({e}). Using faster-whisper for now.", flush=True)
            return False
        self._mlx, self.model_name, self.device = mlx_whisper, repo, "gpu"
        return True

    def describe(self) -> str:
        """One line for the startup log, e.g. 'base.en on cpu, beam 5, vocabulary prompt on, fixes on'."""
        from .stt import _on

        beam = f", beam {self.beam}" if self.backend == "faster-whisper" else ""
        return (f"{self.model_name} ({self.backend}) on {self.device}{beam}, "
                f"vocabulary prompt {'on' if self.prompt else 'off'}, fixes {'on' if _on('JARVIS_STT_FIXES') else 'off'}")

    # ---------- echo cancellation ----------
    def set_echo_cancellation(self, on: bool) -> str:
        """Turn echo cancellation on or off. Returns a sentence saying what happened."""
        if not on:
            if self.echo:
                self.echo.stop()
                self.echo = None
            return "Echo cancellation is off."
        if self.echo and self.echo.running:
            return "Echo cancellation is already on."
        from .echo import SystemAudioAEC
        echo = SystemAudioAEC()
        if not echo.start():
            return f"Echo cancellation couldn't start, so I'm using the plain microphone. {echo.error}"
        self.echo = echo
        return f"Echo cancellation is on ({echo.info.get('mic', 'mic')}, reference from all system audio)."

    @contextmanager
    def _blocks(self) -> Iterator["queue.Queue[np.ndarray]"]:
        """A queue of float32 mono 80 ms blocks: echo-cancelled when that's on and working, else straight from the mic."""
        if self.echo and self.echo.healthy:
            with self.echo.subscribe() as q:
                feed = _Feed(q, self.echo)
                try:
                    yield feed
                finally:
                    feed.close()
            return
        if self.echo and not self.echo.running:  # the helper died: say so once, fall back to the plain mic
            print(f"Echo cancellation stopped: {self.echo.error or 'unknown error'}. Using the plain microphone.", flush=True)
            self.echo = None
        q: "queue.Queue[np.ndarray]" = queue.Queue()
        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                            callback=lambda d, *_: q.put(d[:, 0].copy())):
            yield q

    # ---------- wake word ----------
    def enable_wake_word(self, threshold: float = 0.5) -> None:
        import openwakeword
        from openwakeword.model import Model

        openwakeword.utils.download_models(["hey_jarvis"])
        self.wake = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        self.wake_threshold = threshold

    def wait_for_wake_word(self, stop: Optional[Callable[[], bool]] = None) -> bool:
        """Block until "Hey Jarvis". Returns False if `stop()` said to give up first."""
        with self._blocks() as q:
            while True:
                if stop and stop():
                    return False
                block = np.clip(q.get() * 32768.0, -32768, 32767).astype(np.int16)
                scores = self.wake.predict(block)
                if max(scores.values()) >= self.wake_threshold:
                    self.wake.reset()
                    return True

    # ---------- recording ----------
    def record(self, max_seconds: float = 30, silence_seconds: float = 1.2,
               start_timeout: Optional[float] = None,
               stop: Optional[Callable[[], bool]] = None) -> Optional[np.ndarray]:
        """Record until the speaker pauses. Returns float32 mono audio (empty if nobody spoke
        before start_timeout), or None if `stop()` returned True before speech began."""
        frames, started, quiet_for, t0 = [], False, 0.0, time.time()
        block_s = BLOCK / RATE
        with self._blocks() as q:
            # ~0.4 s to learn the room's noise floor
            recent = [_rms(q.get()) for _ in range(5)]
            floor = np.median(recent)
            threshold = max(0.01, floor * 3)
            # With echo cancellation, the cleaned signal gets quieter as the canceller adapts (e.g. right after
            # it's turned on, or when music starts), so let the floor follow it down while nobody is talking.
            track = self.echo is not None
            while True:
                if not started and stop and stop():
                    return None
                chunk = q.get()
                level = _rms(chunk)
                if track and not started:
                    recent = recent[-4:] + [level]
                    floor = min(floor, float(np.median(recent)))
                    threshold = max(0.01, floor * 3)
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
        from .stt import fix_transcript

        if audio.size < RATE * 0.3:
            return ""
        if self.backend == "mlx":
            r = self._mlx.transcribe(audio.astype(np.float32), path_or_hf_repo=self.model_name, language="en",
                                     initial_prompt=self.prompt, condition_on_previous_text=False)
            text = " ".join(s["text"].strip() for s in r.get("segments", []) if s.get("no_speech_prob", 0) < 0.8)
        else:
            segments, _ = self.model.transcribe(audio, language="en", beam_size=self.beam, vad_filter=True,
                                                initial_prompt=self.prompt)
            text = " ".join(s.text.strip() for s in segments)
        return fix_transcript(text.strip())



class _Feed:
    """Echo-cancelled blocks, but if the helper stops delivering, quietly switch to the plain mic."""

    def __init__(self, q: "queue.Queue", echo):
        self.q, self.echo, self.stream = q, echo, None

    def get(self) -> np.ndarray:
        if self.stream is None:
            while True:
                try:
                    return self.q.get(timeout=0.5)
                except queue.Empty:
                    if not self.echo.healthy:
                        break
            print("Echo cancellation stopped delivering audio; using the plain microphone.", flush=True)
            self.q = queue.Queue()
            self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                                         callback=lambda d, *_: self.q.put(d[:, 0].copy()))
            self.stream.start()
        return self.q.get()

    def close(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)))) if x.size else 0.0


class Mouth:
    """Jarvis's voice. Speech is rendered sentence by sentence and played with afplay, with every
    sentence checked for cut-outs and logged to data/speech.jsonl (see tts.py).
    JARVIS_TTS_PLAYBACK=direct goes back to one plain `say` per reply."""

    def __init__(self, voice: str = "Daniel", rate: int = 185, enabled: bool = True):
        from . import tts
        self.voice, self.rate, self.enabled = voice, rate, enabled
        self.mode = tts.playback_mode()
        self.speaker = tts.Speaker(voice, rate) if self.mode == "render" else None

    def say(self, text: str) -> None:
        if not self.enabled or not text:
            return
        clean = re.sub(r"[*_`#>]|\[(.*?)\]\(.*?\)", r"\1", text)  # strip stray markdown
        with _speaking:  # never two voices at once
            previous = bus.state
            bus.set_state("speaking")
            try:
                if self.speaker is not None:
                    self.speaker.speak(clean)
                else:
                    subprocess.run(["say", "-v", self.voice, "-r", str(self.rate), clean], check=False)
            except KeyboardInterrupt:
                if self.speaker is not None:
                    self.speaker.stop()
                subprocess.run(["killall", "say"], capture_output=True)
            finally:
                bus.set_state(previous if previous != "speaking" else "idle")


_speaking = threading.Lock()


def chime() -> None:
    """Short 'I'm listening' sound."""
    if os.path.exists("/System/Library/Sounds/Tink.aiff"):
        subprocess.Popen(["afplay", "/System/Library/Sounds/Tink.aiff"])
