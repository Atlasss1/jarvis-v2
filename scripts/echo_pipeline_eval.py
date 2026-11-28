"""End-to-end check of echo cancellation in Jarvis's real listening loop, without a microphone.

    PYTHONPATH=. .venv/bin/python scripts/echo_pipeline_eval.py --music song.ogg --speech you.ogg [--tts jarvis.wav]

It builds a simulated room recording (music, and optionally Jarvis's own voice, playing from the Mac's
speakers through a distorting speaker and a reverberant room, with you starting to talk at --speech-at
seconds), then streams it through a stand-in for the jarvis-audio helper. Everything after that is the
real code: SystemAudioAEC (echo.py) -> Ears.record() -> Ears.transcribe(), looped like Input._listen
in "just start talking" mode. The same stream is run twice:

  plain mic      echo cancellation off: Jarvis's normal mic code, fed the simulated mic (what you have today)
  echo-cancelled the reference is what the Mac played

and it prints everything Whisper "heard" in each run. Ideally: plain mic transcribes song lyrics / Jarvis
talking to himself; echo-cancelled transcribes only your sentence.
"""
from __future__ import annotations

import argparse
import os
import stat
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import aec_eval as E  # noqa: E402

RATE = 16000

FAKE_HELPER = textwrap.dedent('''\
    import json, os, sys, time
    import numpy as np
    data = np.fromfile(os.environ["FAKE_STREAM"], dtype=np.float32)
    speed = float(os.environ.get("FAKE_SPEED", "1"))
    sys.stderr.write(json.dumps({"event": "started", "mic": "Simulated mic", "output": "Simulated speakers",
                                 "rate": 48000}) + "\\n"); sys.stderr.flush()
    out, blk, i, t0 = sys.stdout.buffer, 1280 * 2, 0, time.time()
    while True:
        chunk = data[i:i + blk].copy() if i < len(data) else np.zeros(blk, np.float32)
        if os.environ.get("FAKE_NOREF"):
            chunk[1::2] = 0
        if len(chunk) < blk:
            chunk = np.pad(chunk, (0, blk - len(chunk)))
        out.write(chunk.tobytes()); out.flush()
        i += blk
        time.sleep(max(0.0, t0 + (i / 2 / 16000) / speed - time.time()))  # real-time pacing, no drift
''')


def make_helper(folder: Path) -> Path:
    (folder / "fake_helper.py").write_text(FAKE_HELPER)
    sh = folder / "fake-helper"
    sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{folder / "fake_helper.py"}"\n')
    sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    return sh


def build_stream(a, folder: Path) -> tuple:
    far = E.load(a.music, a.seconds, a.music_offset)
    far = far / (np.max(np.abs(far)) + 1e-9) * 0.5
    tts_at = None
    if a.tts:
        tts = E.load(a.tts)
        tts = tts / (np.max(np.abs(tts)) + 1e-9) * 0.6
        tts_at = a.tts_at
        s = int(tts_at * RATE)
        far[s:s + len(tts)] = far[s:s + len(tts)] * 0.3 + tts[: len(far) - s]  # music ducks while Jarvis talks
    near = E.load(a.speech)
    mic, _echo, _near = E.simulate(far, near, a.speech_at, a.echo_db, a.delay_ms)
    path = folder / "stream.raw"
    np.stack([mic, far], 1).astype(np.float32).tofile(path)
    return path, len(mic) / RATE, tts_at


class SimulatedMic:
    """Stands in for sounddevice.InputStream: plays the stream's mic channel in real time, so the
    "plain mic" run uses Jarvis's real plain-mic code path (exactly what you run today)."""
    t0 = 0.0
    mic = np.zeros(0, np.float32)
    speed = 1.0

    def __init__(self, samplerate=16000, channels=1, dtype="float32", blocksize=1280, callback=None, **_):
        self.cb, self.block, self.running = callback, blocksize, False

    def _pump(self):
        import threading  # noqa: F401
        i = int((time.time() - self.t0) * self.speed * RATE) // self.block * self.block
        while self.running:
            due = self.t0 + (i + self.block) / RATE / self.speed
            time.sleep(max(0.0, due - time.time()))
            x = self.mic[i:i + self.block]
            x = np.pad(x, (0, self.block - len(x))).astype(np.float32).reshape(-1, 1)
            self.cb(x, self.block, None, None)
            i += self.block

    def start(self):
        import threading
        self.running = True
        threading.Thread(target=self._pump, daemon=True).start()

    def stop(self):
        self.running = False

    def close(self):
        self.running = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()


def run(label: str, ears, total_s: float, speed: float) -> list:
    """Loop like Input._listen until the stream ends. Returns [(stream time, text)]."""
    heard, t0 = [], time.time()
    while (time.time() - t0) * speed < total_s - 1:
        left = (total_s - (time.time() - t0) * speed) / speed
        if os.getenv("EVAL_TRACE"):
            print(f"  [{label}]   listening from ~{(time.time() - t0) * speed:5.1f}s", flush=True)
        audio = ears.record(max_seconds=20, silence_seconds=1.2, start_timeout=max(0.5, left))
        at = (time.time() - t0) * speed
        if audio is None or not audio.size:
            continue
        text = ears.transcribe(audio)
        heard.append((round(at - len(audio) / RATE, 1), round(len(audio) / RATE, 1), text))
        print(f"  [{label}] ~{heard[-1][0]:5.1f}s  {heard[-1][1]:4.1f}s of audio  -> {text!r}", flush=True)
    return heard


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--music", required=True)
    ap.add_argument("--music-offset", type=float, default=0)
    ap.add_argument("--speech", required=True, help="you talking (any audio file)")
    ap.add_argument("--speech-at", type=float, default=15)
    ap.add_argument("--tts", help="optional: a recording of Jarvis's voice, played by the Mac too")
    ap.add_argument("--tts-at", type=float, default=30)
    ap.add_argument("--seconds", type=float, default=40)
    ap.add_argument("--echo-db", type=float, default=6, help="how much louder the Mac is than you, at the mic")
    ap.add_argument("--delay-ms", type=float, default=40)
    ap.add_argument("--speed", type=float, default=1, help=">1 runs faster than real time (skews the loop)")
    ap.add_argument("--whisper", default="base.en")
    a = ap.parse_args()

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from jarvis import native, voice

    folder = Path(tempfile.mkdtemp(prefix="echo-eval-"))
    helper = make_helper(folder)
    stream, total_s, tts_at = build_stream(a, folder)
    native.build = lambda name="jarvis_audio": helper
    os.environ.update(FAKE_STREAM=str(stream), FAKE_SPEED=str(a.speed))
    print(f"Stream: {total_s:.0f}s of music at {a.echo_db:+.0f} dB vs. your voice; you talk at {a.speech_at:.0f}s"
          + (f"; Jarvis's voice plays at {tts_at:.0f}s" if tts_at is not None else ""), flush=True)

    ears = voice.Ears(a.whisper)
    results = {}
    SimulatedMic.mic = np.fromfile(stream, dtype=np.float32)[0::2]
    SimulatedMic.speed = a.speed
    for label in ("plain mic", "echo-cancelled"):
        print(f"\n{label}:", flush=True)
        if label == "plain mic":
            voice.sd.InputStream = SimulatedMic
            SimulatedMic.t0 = time.time()
        else:
            print("  " + ears.set_echo_cancellation(True), flush=True)
        results[label] = run(label, ears, total_s, a.speed)
        if label != "plain mic":
            print(f"  stats: {ears.echo.stats()}", flush=True)
            ears.set_echo_cancellation(False)

    print("\nSummary")
    for label, heard in results.items():
        words = [t for _, _, t in heard if t]
        print(f"  {label:15s} {len(heard)} recordings, {len(words)} with words: {words}")


if __name__ == "__main__":
    main()
