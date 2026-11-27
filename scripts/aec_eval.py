"""Offline evaluation of jarvis.aec on recorded clips, with a simulated room.

    PYTHONPATH=. .venv/bin/python scripts/aec_eval.py --far music.ogg --near speech.ogg [--whisper]
    PYTHONPATH=. .venv/bin/python scripts/aec_eval.py --wav data/aec-test.wav       # a real --aec-test recording

Simulation: the far-end clip (what the Mac plays) goes through a mildly distorting "speaker" and a
synthetic room impulse response (direct path delay + exponential reverb tail), then the near-end
talker and some noise are added. The canceller gets the mic signal and the clean far-end reference.

Reports echo reduction (ERLE) where only the Mac is playing, how much of your voice survives where
both are talking, and, with --whisper, what Whisper hears in the raw mic vs. the cleaned signal.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis.aec import EchoCanceller  # noqa: E402

RATE = 16000
BLOCK = 1280


def load(path: str, seconds: float = 0, offset: float = 0) -> np.ndarray:
    import av
    with av.open(path) as c:
        res = av.AudioResampler(format="flt", layout="mono", rate=RATE)
        chunks = []
        for frame in c.decode(audio=0):
            for f in res.resample(frame):
                chunks.append(f.to_ndarray().reshape(-1))
        for f in res.resample(None):
            chunks.append(f.to_ndarray().reshape(-1))
    x = np.concatenate(chunks).astype(np.float64)
    x = x[int(offset * RATE):]
    if seconds:
        x = x[: int(seconds * RATE)]
    return x


def rir(delay_ms=35.0, rt60=0.35, length_ms=300, seed=0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int((length_ms + delay_ms) * RATE / 1000)
    t = np.arange(n) / RATE
    h = rng.standard_normal(n) * np.exp(-6.9 * t / rt60) * 0.25
    d = int(delay_ms * RATE / 1000)
    h[:d] = 0
    h[d] = 1.0
    h[d + 1:d + 40] += 0.3 * rng.standard_normal(39) * np.exp(-np.arange(39) / 8)
    return h / np.sqrt(np.sum(h ** 2))


def rms(x):
    return float(np.sqrt(np.mean(np.square(x)) + 1e-20))


def db(x):
    return 20 * np.log10(max(x, 1e-12))


def run_aec(mic, ref, **kw):
    aec = EchoCanceller(**kw)
    out = np.zeros_like(mic)
    t0 = time.time()
    for i in range(0, len(mic) - BLOCK + 1, BLOCK):
        out[i:i + BLOCK] = aec.process(mic[i:i + BLOCK], ref[i:i + BLOCK])
    took = time.time() - t0
    lat = 2 * aec.N
    out = np.concatenate([out[lat:], np.zeros(lat)])  # undo the fixed latency for comparisons
    return out, took, aec


def simulate(far, near, near_start_s, echo_to_near_db, delay_ms, noise_db=-60, distortion=0.6, seed=0):
    n = len(far)
    speaker = np.tanh(distortion * 3 * far) / (distortion * 3) if distortion else far
    echo = np.convolve(speaker, rir(delay_ms, seed=seed))[:n]
    near_full = np.zeros(n)
    s = int(near_start_s * RATE)
    seg = near[: n - s]
    near_full[s:s + len(seg)] = seg
    # set levels: near speech at -26 dBFS, echo relative to it
    near_full *= 10 ** (-26 / 20) / rms(seg)
    echo *= 10 ** ((-26 + echo_to_near_db) / 20) / rms(echo)
    noise = np.random.default_rng(seed + 1).standard_normal(n) * 10 ** (noise_db / 20)
    return echo + near_full + noise, echo, near_full


def report(name, mic, out, echo, near, near_start_s, aec_kw):
    s = int(near_start_s * RATE)
    warm = int(2 * RATE)
    erle = db(rms(mic[warm:s])) - db(rms(out[warm:s])) if s > warm + RATE else float("nan")
    # how much of the near-end survives during double talk: projection of out onto near
    seg = slice(s, len(mic))
    nn = near[seg]
    gain = float(np.dot(out[seg], nn) / (np.dot(nn, nn) + 1e-12))
    resid = out[seg] - gain * nn
    snr_in = db(rms(nn)) - db(rms(mic[seg] - nn))
    snr_out = db(rms(gain * nn)) - db(rms(resid))
    print(f"  {name}: ERLE (echo only) {erle:5.1f} dB | double-talk: voice kept {db(abs(gain)):5.1f} dB, "
          f"voice-to-echo {snr_in:5.1f} → {snr_out:5.1f} dB")
    return erle, snr_in, snr_out


def whisper_words(model, x):
    segs, _ = model.transcribe(x.astype(np.float32), language="en", beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segs).strip()


def wer(ref: str, hyp: str) -> float:
    import re
    r = re.findall(r"[a-z']+", ref.lower())
    h = re.findall(r"[a-z']+", hyp.lower())
    d = np.zeros((len(r) + 1, len(h) + 1), int)
    d[:, 0] = range(len(r) + 1)
    d[0, :] = range(len(h) + 1)
    for i in range(1, len(r) + 1):
        for j in range(1, len(h) + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (r[i - 1] != h[j - 1]))
    return d[len(r), len(h)] / max(1, len(r))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--far", action="append", help="what the Mac plays (music, video, TTS); repeatable")
    ap.add_argument("--near", help="the person talking to Jarvis")
    ap.add_argument("--wav", help="a 3-channel recording from `python -m jarvis --aec-test` (mic, ref, out)")
    ap.add_argument("--seconds", type=float, default=16)
    ap.add_argument("--near-start", type=float, default=8)
    ap.add_argument("--echo-db", type=float, action="append", help="echo level vs. voice at the mic (default 0 and +10)")
    ap.add_argument("--delay-ms", type=float, default=40)
    ap.add_argument("--whisper", action="store_true", help="also transcribe raw vs. cleaned audio")
    a = ap.parse_args()

    model = None
    if a.whisper:
        from faster_whisper import WhisperModel
        model = WhisperModel("base.en", device="cpu", compute_type="int8")

    if a.wav:
        import av
        with av.open(a.wav) as c:
            data = np.concatenate([f.to_ndarray() for f in c.decode(audio=0)], axis=1).astype(np.float64)
        mic, ref = data[0], data[1]
        out, took, aec = run_aec(mic, ref)
        print(f"{a.wav}: {len(mic) / RATE:.1f} s, processed in {took:.2f} s; delay {aec.stats['delay_ms']:.0f} ms")
        print(f"  mic {db(rms(mic)):.1f} dBFS, ref {db(rms(ref)):.1f} dBFS, out {db(rms(out)):.1f} dBFS "
              f"(reduction {db(rms(mic)) - db(rms(out)):.1f} dB)")
        if model:
            print("  raw mic heard:", whisper_words(model, mic) or "(nothing)")
            print("  cleaned heard:", whisper_words(model, out) or "(nothing)")
        return

    near = load(a.near)
    for far_path in a.far:
        far = load(far_path, a.seconds, offset=5)
        if len(far) < a.seconds * RATE:
            far = np.pad(far, (0, int(a.seconds * RATE) - len(far)))
        print(f"\nFar: {Path(far_path).name}  |  near: {Path(a.near).name}  |  delay {a.delay_ms:.0f} ms")
        clean_text = whisper_words(model, near[: int((a.seconds - a.near_start) * RATE)]) if model else ""
        if model:
            print(f"  near-end alone, Whisper hears: {clean_text}")
        for edb in a.echo_db or [0.0, 10.0]:
            mic, echo, nearf = simulate(far, near, a.near_start, edb, a.delay_ms)
            print(f" echo {edb:+.0f} dB vs. voice:")
            for label, kw in [("linear only", {"suppress": False}), ("linear + suppressor", {})]:
                out, took, aec = run_aec(mic, far, **kw)
                report(label, mic, out, echo, nearf, a.near_start, kw)
            print(f"    ({len(mic) / RATE:.0f} s of audio processed in {took:.2f} s; delay found {aec.stats['delay_ms']:.0f} ms)")
            if model:
                s = int(a.near_start * RATE)
                print(f"    Whisper, echo only (should be empty): raw: {whisper_words(model, mic[:s])!r}")
                print(f"                                     cleaned: {whisper_words(model, out[:s])!r}")
                raw_t, out_t = whisper_words(model, mic[s:]), whisper_words(model, out[s:])
                print(f"    Whisper, while you talk: raw WER {wer(clean_text, raw_t):.0%}: {raw_t!r}")
                print(f"                         cleaned WER {wer(clean_text, out_t):.0%}: {out_t!r}")


if __name__ == "__main__":
    main()
