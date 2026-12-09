"""Speaking, with a flight recorder: how Jarvis's voice gets to the speakers, and why it sometimes doesn't.

Before (until Dec 4, 2026) every reply was one `say -v Daniel "<whole reply>"`. macOS synthesized it
live while playing it, so when the Mac was busy (Holo-Viewer camera + body tracking, a screen
recording, Whisper) the synthesizer could fall behind and the audio stuttered or dropped out.
Nothing was logged, so a cut-out left no trace.

Now (JARVIS_TTS_PLAYBACK=render, the default):
  1. The reply is split into sentences.
  2. Each sentence is rendered to a WAV file with `say -o` (much faster than real time), one sentence
     ahead of playback, so the next one is ready the moment the current one ends.
  3. `afplay` plays the finished file. Playback can't starve for synthesized audio any more.
  4. Every sentence is checked and logged to data/speech.jsonl:
       - ended early: afplay returned well before the file's length (killed, device error) ->
         "cut": "early_exit" and, by default, the sentence is played once more;
       - went silent: with echo cancellation on, the jarvis-audio helper taps everything the Mac plays.
         If that tap goes silent for 0.4 s+ while the file says Jarvis should be talking, the audio
         dropped at the device level -> "cut": "dropout" (logged only; replaying can't be judged);
       - context: load average, the output device, whether the echo canceller restarted around then.
  If rendering fails (an odd voice, a sandbox), it falls back to plain `say` for that sentence and
  logs "mode": "direct", so speech never goes silent because of this.

Voice engine (Dec 9, 2026): with ELEVENLABS_API_KEY set, each sentence is rendered by ElevenLabs
(voice JARVIS_VOICE_ID, default MwOamgNkhLHYg982V5m3, model eleven_flash_v2_5, streaming endpoint)
instead of `say -o`; any failure (no network, out of credits, bad key) falls back to `say` for that
sentence automatically. See eleven.py. JARVIS_TTS_ENGINE=say keeps the macOS voice.

JARVIS_TTS_PLAYBACK=direct restores the old one-shot `say`. JARVIS_SPEECH_RETRY=off stops the
replay. `python -m jarvis --speech-test` speaks a test paragraph and prints what the log saw.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
LOG_PATH = ROOT / "data" / "speech.jsonl"
LOG_MAX_BYTES = 2_000_000          # keep the log small: rotate to speech.jsonl.1 past this

MAX_CHUNK = 240                    # characters per rendered chunk (long sentences are split at commas)
EARLY_FRACTION = 0.85              # a sentence that stops before 85% of its length (minus slack) was cut
EARLY_SLACK_S = 0.15
BLOCK_S = 0.08                     # the echo helper's block length (voice.py BLOCK / RATE)
LOUD_DB = -38.0                    # the rendered file is "talking" above this (dBFS, per 80 ms block)
SILENT_DB = -65.0                  # the system tap is "silent" below this
DROPOUT_S = 0.4                    # this long silent on the tap while the file talks = a dropout
ALIGN_BLOCKS = 3                   # tap latency/jitter allowance: compare against the file's ±240 ms envelope


def _on(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in {"on", "1", "true", "yes"}


def playback_mode() -> str:
    m = os.getenv("JARVIS_TTS_PLAYBACK", "render").strip().lower()
    return m if m in {"render", "direct"} else "render"


# ------------------------------------------------------------------ text
def split_sentences(text: str, max_chars: int = MAX_CHUNK) -> List[str]:
    """Sentence-sized chunks for rendering. Keeps punctuation (it shapes the intonation); splits
    over-long sentences at commas/semicolons, then at spaces."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?…])\s+(?=[\"'(\[]?[A-Z0-9])", text)
    out: List[str] = []
    for p in parts:
        while len(p) > max_chars:
            cut = max(p.rfind(", ", 0, max_chars), p.rfind("; ", 0, max_chars), p.rfind(": ", 0, max_chars))
            if cut < max_chars // 3:
                cut = p.rfind(" ", 0, max_chars)
            if cut <= 0:              # one huge word: hard cut
                out.append(p[:max_chars])
                p = p[max_chars:]
                continue
            out.append(p[:cut + 1].strip())
            p = p[cut + 1:].strip()
        if p:
            out.append(p)
    # glue tiny fragments ("Yes." "Sir.") onto the next chunk so the voice doesn't pause between them
    merged: List[str] = []
    for p in out:
        if merged and len(merged[-1]) < 12 and len(merged[-1]) + len(p) < max_chars:
            merged[-1] = merged[-1] + " " + p
        else:
            merged.append(p)
    return merged


# ------------------------------------------------------------------ checks (pure, tested)
def ended_early(expected_s: float, wall_s: float) -> bool:
    """afplay returned well before the file could have finished playing."""
    return expected_s > 0.3 and wall_s < expected_s * EARLY_FRACTION - EARLY_SLACK_S


def block_db(x: np.ndarray, block: int) -> np.ndarray:
    """Per-block level in dBFS."""
    n = len(x) // block
    if n == 0:
        return np.zeros(0)
    b = x[: n * block].astype(np.float64).reshape(n, block)
    return 10 * np.log10(np.maximum(np.mean(b * b, axis=1), 1e-12))


def find_dropout(file_db: Sequence[float], tap_db: Sequence[float], block_s: float = BLOCK_S,
                 loud_db: float = LOUD_DB, silent_db: float = SILENT_DB, min_s: float = DROPOUT_S,
                 align: int = ALIGN_BLOCKS) -> Optional[dict]:
    """The longest stretch where the rendered speech should be audible but the system-audio tap
    heard nothing. file_db / tap_db: per-block levels, both starting when playback started.
    Returns {"at_s", "silent_s"} if it lasts at least min_s, else None."""
    f = np.asarray(file_db, dtype=float)
    t = np.asarray(tap_db, dtype=float)
    n = min(len(f), len(t))
    if n == 0:
        return None
    # "the file is talking around here": max over ±align blocks, so a little tap latency doesn't count
    talk = np.array([f[max(0, i - align): i + align + 1].max() > loud_db for i in range(n)])
    # only judge the inside of the file: the tap starts and ends a little late
    talk[: align] = False
    talk[max(0, n - align):] = False
    silent = t[:n] < silent_db
    best, run, start, best_start = 0, 0, 0, 0
    for i in range(n):
        if talk[i] and silent[i]:
            if run == 0:
                start = i
            run += 1
            if run > best:
                best, best_start = run, start
        else:
            run = 0
    if best * block_s >= min_s:
        return {"at_s": round(best_start * block_s, 2), "silent_s": round(best * block_s, 2)}
    return None


# ------------------------------------------------------------------ the log
class SpeechLog:
    """data/speech.jsonl: one line per spoken chunk (and a few events). Small and append-only."""

    def __init__(self, path: Optional[Path] = None, max_bytes: int = LOG_MAX_BYTES):
        self.path, self.max_bytes = Path(path or LOG_PATH), max_bytes   # LOG_PATH looked up now, so tests can move it
        self._lock = threading.Lock()

    def write(self, rec: dict) -> None:
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > self.max_bytes:
                    self.path.replace(self.path.with_name(self.path.name + ".1"))
                with self.path.open("a") as f:
                    f.write(json.dumps(rec) + "\n")
        except OSError:
            pass  # logging must never stop Jarvis talking

    def recent(self, n: int = 200) -> List[dict]:
        try:
            lines = self.path.read_text().splitlines()[-n:]
        except OSError:
            return []
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out


def summarize(records: List[dict]) -> str:
    """A few lines for --speech-test and for Jarvis ("why does your voice cut out?")."""
    said = [r for r in records if r.get("kind") == "chunk"]
    if not said:
        return "No speech logged yet."
    cuts = [r for r in said if r.get("cut")]
    direct = sum(1 for r in said if r.get("mode") == "direct")
    lines = [f"{len(said)} sentences spoken, {len(cuts)} cut out"
             + (f", {direct} played with plain say (rendering failed)" if direct else "") + "."]
    eleven = [r for r in said if r.get("engine") == "eleven" and not r.get("retry")]
    fell = [r for r in said if r.get("fallback") and not r.get("retry")]
    if eleven or fell:
        firsts = sorted(r["first_audio_s"] for r in eleven if r.get("first_audio_s"))
        med = f", median {firsts[len(firsts) // 2]:.2f} s to first audio" if firsts else ""
        line = f"ElevenLabs voiced {len(eleven)}{med}."
        if fell:
            why: dict = {}
            for r in fell:
                why[r["fallback"]] = why.get(r["fallback"], 0) + 1
            line += " Fell back to say for " + ", ".join(f"{n} ({k})" for k, n in why.items()) + "."
        lines.append(line)
    for r in cuts[-5:]:
        ctx = []
        if r.get("aec_restart_s") is not None:
            ctx.append(f"echo helper restarted {r['aec_restart_s']} s before")
        if r.get("load1") is not None:
            ctx.append(f"load {r['load1']}")
        if r.get("output"):
            ctx.append(f"output {r['output']}")
        what = {"early_exit": f"stopped at {r.get('wall_s')} of {r.get('expected_s')} s",
                "dropout": f"went silent for {r.get('dropout', {}).get('silent_s')} s at {r.get('dropout', {}).get('at_s')} s"
                }.get(r["cut"], r["cut"])
        lines.append(f"- {r['t']} {r['cut']}: {what}; \"{r.get('text', '')[:50]}\"" + (f" ({', '.join(ctx)})" if ctx else ""))
    return "\n".join(lines)


# ------------------------------------------------------------------ rendering and playing
def _riff_pcm16(path: Path) -> Optional[Tuple[int, int, bytes]]:
    """Minimal RIFF reader for 16-bit PCM WAVs the wave module refuses (e.g. WAVE_FORMAT_EXTENSIBLE
    headers or extra chunks from Core Audio). Returns (rate, channels, data) or None."""
    try:
        b = Path(path).read_bytes()
    except OSError:
        return None
    if len(b) < 12 or b[:4] != b"RIFF" or b[8:12] != b"WAVE":
        return None
    pos, rate, ch, bits, data = 12, 0, 0, 0, None
    while pos + 8 <= len(b):
        cid, size = b[pos:pos + 4], int.from_bytes(b[pos + 4:pos + 8], "little")
        body = b[pos + 8:pos + 8 + size]
        if cid == b"fmt " and len(body) >= 16:
            ch = int.from_bytes(body[2:4], "little")
            rate = int.from_bytes(body[4:8], "little")
            bits = int.from_bytes(body[14:16], "little")
        elif cid == b"data":
            data = body
        pos += 8 + size + (size & 1)
    if data is None or bits != 16 or not rate or not ch:
        return None
    return rate, ch, data[: len(data) - len(data) % (2 * ch)]


def wav_seconds(path: Path) -> Tuple[float, Optional[np.ndarray]]:
    """Length of a WAV in seconds and its mono samples (float32), or (0, None) if unreadable/empty."""
    try:
        with wave.open(str(path), "rb") as w:
            n, rate, ch, width = w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()
            raw = w.readframes(n)
    except (OSError, wave.Error, EOFError):
        alt = _riff_pcm16(path)
        if alt is None:
            return 0.0, None
        rate, ch, raw = alt
        width, n = 2, len(raw) // (2 * ch)
    if n == 0 or rate == 0 or width != 2:
        return 0.0, None
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return n / rate, x


class SayRenderer:
    """`say -o file.wav` for one chunk."""

    def __init__(self, voice: str, rate: int, folder: Optional[Path] = None):
        self.voice, self.rate = voice, rate
        self.folder = Path(folder or tempfile.mkdtemp(prefix="jarvis-tts-"))

    def __call__(self, text: str, i: int) -> Tuple[Optional[Path], float, Optional[np.ndarray]]:
        path = self.folder / f"chunk{i % 4}.wav"   # a small ring of files: one playing, one rendering
        try:
            r = subprocess.run(["say", "-v", self.voice, "-r", str(self.rate), "-o", str(path),
                                "--file-format=WAVE", "--data-format=LEI16@22050", text],
                               capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None, 0.0, None
        if r.returncode != 0:
            return None, 0.0, None
        secs, samples = wav_seconds(path)
        return (path, secs, samples) if secs > 0 else (None, 0.0, None)


def make_renderer(voice: str, rate: int, folder: Optional[Path] = None) -> Callable:
    """ElevenLabs when a key is configured (falling back to say per sentence), else say."""
    say = SayRenderer(voice, rate, folder)
    try:
        from . import eleven
        if eleven.engine() == "eleven":
            return eleven.ElevenRenderer(say, say.folder)
    except Exception:
        pass
    return say


class AfPlayer:
    """`afplay file` (blocking); stop() ends it early on purpose (Ctrl-C)."""

    def __init__(self):
        self.proc: Optional[subprocess.Popen] = None

    def __call__(self, path: Path) -> int:
        self.proc = subprocess.Popen(["afplay", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            return self.proc.wait()
        finally:
            self.proc = None

    def stop(self) -> None:
        p = self.proc
        if p and p.poll() is None:
            p.terminate()


def say_direct(voice: str, rate: int, text: str) -> int:
    return subprocess.run(["say", "-v", voice, "-r", str(rate), text], check=False).returncode


def context() -> dict:
    """What was going on: load, output device, echo canceller state. Cheap; failures are skipped."""
    ctx: dict = {}
    try:
        ctx["load1"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    try:
        from . import voice
        echo = voice.current.echo if voice.current else None
        if echo is not None:
            ctx["aec"] = "healthy" if echo.healthy else ("running" if echo.running else "stopped")
            ctx["output"] = echo.info.get("output")
            last = getattr(echo, "last_restart_at", 0.0)
            if last:
                ctx["aec_restart_s"] = round(time.time() - last, 1)
    except Exception:
        pass
    return ctx


class TapWatch:
    """While a chunk plays, collect the system-audio tap's level per block (echo cancellation only)."""

    def __init__(self):
        self.levels: List[float] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "TapWatch":
        try:
            from . import voice
            echo = voice.current.echo if voice.current else None
        except Exception:
            echo = None
        if echo is None or not echo.healthy:
            return self
        self._thread = threading.Thread(target=self._run, args=(echo,), daemon=True)
        self._thread.start()
        return self

    def _run(self, echo) -> None:
        with echo.subscribe(raw=True) as q:
            while not self._stop.is_set():
                try:
                    _mic, ref, _out = q.get(timeout=0.2)
                except queue.Empty:
                    continue
                self.levels.append(float(10 * np.log10(max(float(np.mean(np.square(ref))), 1e-12))))

    def stop(self) -> Optional[List[float]]:
        if self._thread is None:
            return None
        self._stop.set()
        self._thread.join(timeout=1)
        return self.levels


# ------------------------------------------------------------------ the speaker
class Speaker:
    """Speak text sentence by sentence: render ahead, play, check, log. All the moving parts can be
    swapped for tests (render, play, direct, tap, clock, log)."""

    def __init__(self, voice: str = "Daniel", rate: int = 185, *, render: Optional[Callable] = None,
                 play: Optional[Callable[[Path], int]] = None, direct: Optional[Callable[[str], int]] = None,
                 tap: Optional[Callable[[], object]] = None, clock: Callable[[], float] = time.monotonic,
                 log: Optional[SpeechLog] = None, retry: Optional[bool] = None,
                 ctx: Callable[[], dict] = context):
        self.voice, self.rate = voice, rate
        self.render = render or make_renderer(voice, rate)
        self.player = play or AfPlayer()
        self.direct = direct or (lambda text: say_direct(self.voice, self.rate, text))
        self.tap = tap or TapWatch
        self.clock = clock
        self.log = log or SpeechLog()
        self.retry = _on("JARVIS_SPEECH_RETRY", "on") if retry is None else retry
        self.ctx = ctx
        self.stopped = False

    def stop(self) -> None:
        """Stop speaking now (Ctrl-C)."""
        self.stopped = True
        stop = getattr(self.player, "stop", None)
        if stop:
            stop()

    def speak(self, text: str) -> dict:
        """Blocks until said. Returns {"chunks", "cuts", "retried"} for tests and --speech-test."""
        self.stopped = False
        chunks = split_sentences(text)
        result = {"chunks": len(chunks), "cuts": 0, "retried": 0}
        if not chunks:
            return result
        utter = f"{int(time.time() * 1000) % 10_000_000:07d}"
        # render one chunk ahead in a thread, so the next sentence is ready when this one ends
        ready: "queue.Queue" = queue.Queue(maxsize=1)

        def put(item) -> bool:
            while not self.stopped:
                try:
                    ready.put(item, timeout=0.2)
                    return True
                except queue.Full:
                    continue
            return False

        def renderer() -> None:
            for i, c in enumerate(chunks):
                if self.stopped:
                    break
                try:
                    res = tuple(self.render(c, i))
                    item = (c, *res[:3], res[3] if len(res) > 3 else None)
                except Exception:
                    item = (c, None, 0.0, None, None)
                if not put(item):
                    return
            put(None)

        threading.Thread(target=renderer, name="tts-render", daemon=True).start()
        i = 0
        while not self.stopped:
            try:
                item = ready.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None or self.stopped:
                break
            chunk, path, secs, samples, meta = item
            cut = self._play_one(utter, i, chunk, path, secs, samples, result, meta=meta)
            if cut == "early_exit" and self.retry and not self.stopped and path is not None:
                result["retried"] += 1
                self._play_one(utter, i, chunk, path, secs, samples, result, retry=True, meta=meta)
            i += 1
        return result

    def _play_one(self, utter: str, i: int, chunk: str, path: Optional[Path], secs: float,
                  samples: Optional[np.ndarray], result: dict, retry: bool = False,
                  meta: Optional[dict] = None) -> Optional[str]:
        rec = {"kind": "chunk", "utter": utter, "i": i, "text": chunk[:120], "chars": len(chunk)}
        if meta:
            rec.update(meta)
            if meta.get("engine"):
                result.setdefault("engines", []).append(meta["engine"])
        if retry:
            rec["retry"] = True
        if path is None:   # rendering failed: say it the old way so Jarvis still talks
            t0 = self.clock()
            rc = self.direct(chunk)
            rec.update(mode="direct", rc=rc, wall_s=round(self.clock() - t0, 2), **self.ctx())
            self.log.write(rec)
            return None
        watch = self.tap()
        if hasattr(watch, "start"):
            watch = watch.start() or watch
        t0 = self.clock()
        rc = self.player(path)
        wall = self.clock() - t0
        tap_levels = watch.stop() if hasattr(watch, "stop") else None
        rec.update(mode="render", rc=rc, expected_s=round(secs, 2), wall_s=round(wall, 2), **self.ctx())
        cut = None
        if self.stopped:
            rec["stopped"] = True     # you stopped it (Ctrl-C): not a cut-out
        elif ended_early(secs, wall):
            cut = "early_exit"
        elif tap_levels is not None and samples is not None and len(samples):
            rate = len(samples) / max(secs, 1e-9)
            file_db = block_db(samples, max(1, int(round(rate * BLOCK_S))))
            drop = find_dropout(file_db, tap_levels)
            rec["tap_blocks"] = len(tap_levels)
            if drop:
                cut = "dropout"
                rec["dropout"] = drop
        if cut:
            rec["cut"] = cut
            result["cuts"] += 1
            print(f"\033[2m(speech: {cut} on \"{chunk[:40]}…\", logged to data/speech.jsonl)\033[0m", flush=True)
        self.log.write(rec)
        return cut


SPEECH_TEST = ("This is a speech test, sir. I'm going to talk for a little while so we can see whether my "
               "voice cuts out. If it does, the log will say when, for how long, and what else was happening. "
               "Feel free to open the Holo-Viewer or start a screen recording while I talk, since that's when "
               "it seemed to happen before. One, two, three, four, five, six, seven, eight, nine, ten. That's the test.")


def speech_test(voice: str = "Daniel", rate: int = 185, rounds: int = 3) -> str:
    """Speak a test paragraph a few times (direct `say` vs rendered) and report what the log saw."""
    log = SpeechLog()
    start = len(log.recent(100000))
    sp = Speaker(voice, rate, log=log)
    for r in range(rounds):
        print(f"round {r + 1}/{rounds} …", flush=True)
        sp.speak(SPEECH_TEST)
    new = log.recent(100000)[start:]
    from . import eleven
    return summarize(new) + "\n" + eleven.Usage().summary(days=1) + f"\nFull log: {LOG_PATH}"
