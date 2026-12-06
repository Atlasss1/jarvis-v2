"""Voiceprints: who is speaking? Local speaker embeddings compared against enrolled people.

Two backends, picked automatically (JARVIS_VOICEPRINT_BACKEND=auto|onnx|builtin):

* onnx     a real speaker-verification network (WeSpeaker ResNet34 or 3D-Speaker CAM++, ~7-27 MB) run
           with onnxruntime, which openWakeWord already installs. Accurate (about 1% equal error rate on
           VoxCeleb). Needs the model file in data/models/ (one curl command, see docs/GUIDE.md › Voiceprint).
* builtin  numpy only, works out of the box: statistics of MFCCs over the voiced frames. Fine for telling
           you from the TV, Jarvis's own voice or a much higher/lower voice; NOT good enough to tell two
           similar voices apart. Use it to try the gate, use onnx to rely on it.

Nothing but embeddings is stored: data/voiceprints.json holds, per person, a few hundred numbers per
3-second window of the enrollment speech. No audio is kept, and the gate never writes audio anywhere.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

RATE = 16000
ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
STORE = DATA / "voiceprints.json"
MODELS = DATA / "models"
# Looked for in this order; the first that exists wins. (JARVIS_VOICEPRINT_MODEL overrides.)
MODEL_FILES = ["wespeaker_en_voxceleb_resnet34.onnx", "wespeaker_en_voxceleb_CAM++.onnx",
               "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx", "voiceprint.onnx"]

WINDOW_S = 3.0          # enrollment speech is cut into windows this long, one embedding each
MIN_VOICED_S = 0.6      # below this much voiced speech a score isn't trustworthy ("short")
# Starting thresholds before calibration (cosine similarity). Enrollment computes a personal one.
DEFAULT_THRESHOLD = {"onnx": 0.45, "builtin": 0.45}
SD_FLOOR = 0.02         # builtin: keeps one very steady feature from dominating the distance


# ------------------------------------------------------------------ features
def load_audio(path: str) -> np.ndarray:
    """Any audio/video file -> float32 mono 16 kHz, via PyAV (installed with faster-whisper)."""
    import av

    out = []
    with av.open(str(path)) as c:
        stream = next(s for s in c.streams if s.type == "audio")
        rs = av.AudioResampler(format="flt", layout="mono", rate=RATE)
        for frame in c.decode(stream):
            for f in rs.resample(frame):
                out.append(f.to_ndarray().reshape(-1))
        for f in rs.resample(None):
            out.append(f.to_ndarray().reshape(-1))
    return np.concatenate(out).astype(np.float32) if out else np.zeros(0, np.float32)


_MEL_CACHE: Dict[tuple, np.ndarray] = {}


def _mel_bank(n_mels: int, n_fft: int, rate: int = RATE, fmin: float = 20.0, fmax: float = 0.0) -> np.ndarray:
    key = (n_mels, n_fft, rate, fmin, fmax)
    if key in _MEL_CACHE:
        return _MEL_CACHE[key]
    fmax = fmax or rate / 2
    mel = lambda f: 1127.0 * np.log(1.0 + np.asarray(f) / 700.0)  # noqa: E731  (Kaldi's mel scale)
    pts = np.linspace(mel(fmin), mel(fmax), n_mels + 2)
    freqs = mel(np.arange(n_fft // 2 + 1) * rate / n_fft)
    bank = np.zeros((n_mels, n_fft // 2 + 1), np.float32)
    for m in range(n_mels):
        lo, mid, hi = pts[m], pts[m + 1], pts[m + 2]
        up = (freqs - lo) / (mid - lo)
        down = (hi - freqs) / (hi - mid)
        bank[m] = np.clip(np.minimum(up, down), 0, None)
    _MEL_CACHE[key] = bank
    return bank


def fbank(audio: np.ndarray, n_mels: int = 80) -> np.ndarray:
    """Kaldi-style log mel filterbank (25 ms Povey window, 10 ms hop, pre-emphasis 0.97, int16 scale),
    the input WeSpeaker / 3D-Speaker models were trained on. Returns (frames, n_mels)."""
    x = np.asarray(audio, np.float32) * 32768.0
    win, hop, n_fft = 400, 160, 512
    if x.size < win:
        return np.zeros((0, n_mels), np.float32)
    n = 1 + (x.size - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    frames = x[idx].astype(np.float64)
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1]
    frames[:, 0] *= 1 - 0.97
    frames *= (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(win) / (win - 1))) ** 0.85
    power = np.abs(np.fft.rfft(frames, n_fft)) ** 2
    feats = np.log(np.maximum(power @ _mel_bank(n_mels, n_fft).T, np.finfo(np.float32).eps))
    return feats.astype(np.float32)


def voiced(feats: np.ndarray, margin_db: float = 30.0) -> np.ndarray:
    """Mask of frames loud enough to be speech: within margin_db of the loudest frames."""
    if not len(feats):
        return np.zeros(0, bool)
    energy = feats.mean(axis=1)
    top = np.percentile(energy, 95)
    # within margin_db of the loudest frames (dB -> natural-log power units), and not digital silence
    return (energy > top - margin_db * np.log(10) / 10) & (energy > 2.0)


def voiced_seconds(audio: np.ndarray) -> float:
    f = fbank(audio, 40)
    return float(voiced(f).sum()) * 0.01


def _dct_matrix(n_in: int, n_out: int) -> np.ndarray:
    k = np.arange(n_out)[:, None]
    n = np.arange(n_in)[None, :]
    m = np.cos(np.pi * k * (2 * n + 1) / (2 * n_in)) * np.sqrt(2.0 / n_in)
    m[0] /= np.sqrt(2)
    return m.astype(np.float32)


# ------------------------------------------------------------------ embedders
class BuiltinEmbedder:
    """MFCC statistics: mean and spread of 1..19 cepstra and their deltas over voiced frames,
    plus a coarse long-term spectrum. Each block is scaled so it counts about equally."""
    name = "builtin"
    _dct = _dct_matrix(40, 20)

    def embed(self, audio: np.ndarray) -> Optional[np.ndarray]:
        f = fbank(audio, 40)
        mask = voiced(f)
        if mask.sum() < 20:
            return None
        mfcc = (f[mask] @ self._dct.T)[:, 1:]
        delta = np.diff(mfcc, axis=0) if len(mfcc) > 1 else np.zeros_like(mfcc)
        ltas = f[mask].mean(axis=0)
        parts = [mfcc.mean(0) / 10.0, mfcc.std(0) / 5.0, delta.std(0) / 3.0, (ltas - ltas.mean()) / 4.0]
        v = np.concatenate(parts).astype(np.float32)
        return v / (np.linalg.norm(v) + 1e-9)


class OnnxEmbedder:
    """A WeSpeaker-style network: input (1, frames, 80) mean-normalized fbank, output one embedding."""
    name = "onnx"

    def __init__(self, path: Path):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.log_severity_level = 3
        self.path = Path(path)
        self.sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])
        self.input = self.sess.get_inputs()[0].name
        self.dims = self.sess.get_inputs()[0].shape[-1] if isinstance(self.sess.get_inputs()[0].shape[-1], int) else 80

    def embed(self, audio: np.ndarray) -> Optional[np.ndarray]:
        f = fbank(audio, self.dims if isinstance(self.dims, int) else 80)
        mask = voiced(f)
        if mask.sum() < 20:
            return None
        f = f - f.mean(axis=0, keepdims=True)  # cepstral mean normalization, as in training
        out = self.sess.run(None, {self.input: f[None].astype(np.float32)})[0]
        v = np.asarray(out, np.float32).reshape(-1)
        return v / (np.linalg.norm(v) + 1e-9)


def find_model() -> Optional[Path]:
    env = os.getenv("JARVIS_VOICEPRINT_MODEL", "").strip()
    if env:
        p = Path(env).expanduser()
        return p if p.exists() else None
    for name in MODEL_FILES:
        if (MODELS / name).exists():
            return MODELS / name
    return None


_embedder = None
_embedder_lock = threading.Lock()


def get_embedder(backend: str = ""):
    """The configured embedder (cached). auto = onnx if a model file is present, else builtin."""
    global _embedder
    backend = (backend or os.getenv("JARVIS_VOICEPRINT_BACKEND", "auto")).strip().lower()
    with _embedder_lock:
        if _embedder is not None and (backend == "auto" or _embedder.name == backend):
            return _embedder
        if backend in ("auto", "onnx"):
            model = find_model()
            if model:
                try:
                    _embedder = OnnxEmbedder(model)
                    return _embedder
                except Exception as e:
                    print(f"Voiceprint model {model.name} couldn't load ({e}); using the built-in one.", flush=True)
            elif backend == "onnx":
                print("JARVIS_VOICEPRINT_BACKEND=onnx but no model in data/models/; using the built-in one.", flush=True)
        _embedder = BuiltinEmbedder()
        return _embedder


def windows(audio: np.ndarray, seconds: float = WINDOW_S) -> List[np.ndarray]:
    """Cut speech into ~seconds windows (half-overlapping), skipping ones that are mostly silence."""
    n, hop = int(seconds * RATE), int(seconds * RATE / 2)
    out = []
    for start in range(0, max(1, audio.size - n + 1), hop):
        w = audio[start:start + n]
        if w.size >= n * 0.8 and voiced_seconds(w) >= seconds * 0.4:
            out.append(w)
    return out


# ------------------------------------------------------------------ store
def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / ((np.linalg.norm(a) * np.linalg.norm(b)) + 1e-9))


@dataclass
class Person:
    name: str
    backend: str
    embeddings: List[List[float]] = field(default_factory=list)
    threshold: Optional[float] = None    # personal threshold from calibration
    enrolled: str = ""
    seconds: float = 0.0

    @property
    def centroid(self) -> np.ndarray:
        e = np.asarray(self.embeddings, np.float32)
        c = e.mean(axis=0)
        return c / (np.linalg.norm(c) + 1e-9)

    def score(self, vec: np.ndarray) -> float:
        """Similarity in 0..1, higher = more like this person. onnx: cosine to the centroid.
        builtin: exp(-z), z = RMS distance from the mean in units of this person's own variation
        (all speech looks alike to MFCC averages, so plain cosine barely separates voices)."""
        e = np.asarray(self.embeddings, np.float32)
        return _similarity(vec, e, self.backend)


def _similarity(vec: np.ndarray, e: np.ndarray, backend: str) -> float:
    if backend == "builtin":
        z = (vec - e.mean(axis=0)) / (e.std(axis=0) + SD_FLOOR)
        return float(np.exp(-np.sqrt(np.mean(z * z))))
    c = e.mean(axis=0)
    return cosine(vec, c / (np.linalg.norm(c) + 1e-9))


class VoiceprintStore:
    """data/voiceprints.json: {"people": {name: {...}}}. Only embeddings, never audio."""

    def __init__(self, path: Path = STORE):
        self.path = Path(path)
        self.people: Dict[str, Person] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            for name, p in raw.get("people", {}).items():
                self.people[name] = Person(name=name, backend=p["backend"], embeddings=p["embeddings"],
                                           threshold=p.get("threshold"), enrolled=p.get("enrolled", ""),
                                           seconds=p.get("seconds", 0.0))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"note": "Speaker embeddings only (no audio). Delete this file to forget everyone.",
                "people": {n: {"backend": p.backend, "threshold": p.threshold, "enrolled": p.enrolled,
                               "seconds": round(p.seconds, 1),
                               "embeddings": [[round(float(x), 5) for x in e] for e in p.embeddings]}
                           for n, p in self.people.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def for_backend(self, backend: str) -> List[Person]:
        return [p for p in self.people.values() if p.backend == backend]

    def remove(self, name: str) -> bool:
        key = self._key(name)
        if key:
            del self.people[key]
            return True
        return False

    def _key(self, name: str) -> Optional[str]:
        for k in self.people:
            if k.lower() == name.lower():
                return k
        return None


def calibrate(embs: List[np.ndarray], backend: str) -> float:
    """A personal threshold: how similar your own held-out windows are to the rest of your voiceprint,
    minus a safety margin. Never above the self-similarity it measured, never below the backend floor."""
    if len(embs) < 4:
        return DEFAULT_THRESHOLD.get(backend, 0.5)
    e = np.asarray(embs, np.float32)
    s = np.asarray([_similarity(e[i], np.delete(e, i, axis=0), backend) for i in range(len(e))])
    if backend == "builtin":  # accept anything as close as your own 90th-percentile window, plus 30%
        z90 = -np.log(max(float(np.percentile(s, 10)), 1e-6))
        return round(float(np.clip(np.exp(-z90 * 1.3), 0.30, 0.70)), 3)
    return round(float(np.clip(np.percentile(s, 5) - 0.15, 0.30, 0.55)), 3)


def enroll(name: str, audio: np.ndarray, store: Optional[VoiceprintStore] = None, append: bool = False) -> Person:
    """Make (or extend) someone's voiceprint from ~1 minute of their speech."""
    store = store or VoiceprintStore()
    emb = get_embedder()
    ws = windows(audio)
    vecs = [v for v in (emb.embed(w) for w in ws) if v is not None]
    if len(vecs) < 3:
        raise ValueError(f"Only {len(vecs)} usable {WINDOW_S:.0f}-second stretches of speech; "
                         "record at least 30 seconds of talking (a minute is better).")
    key = store._key(name) or name
    old = store.people.get(key)
    if append and old and old.backend == emb.name:
        vecs = [np.asarray(e, np.float32) for e in old.embeddings] + vecs
        seconds = old.seconds + audio.size / RATE
    else:
        seconds = audio.size / RATE
    person = Person(name=key, backend=emb.name, embeddings=[v.tolist() for v in vecs],
                    threshold=calibrate(vecs, emb.name), enrolled=time.strftime("%Y-%m-%d %H:%M"),
                    seconds=seconds)
    store.people[key] = person
    store.save()
    return person


# ------------------------------------------------------------------ verification
@dataclass
class VoiceResult:
    name: Optional[str]          # best-matching enrolled person (even if below threshold)
    score: float                 # cosine similarity to that person
    threshold: float
    ok: bool                     # score >= threshold
    short: bool = False          # too little voiced speech to judge
    backend: str = ""
    seconds: float = 0.0         # time spent scoring
    detail: str = ""

    def describe(self) -> str:
        if self.detail:
            return self.detail
        who = self.name or "nobody enrolled"
        return f"voice {'matches' if self.ok else 'does not match'} {who} ({self.score:.2f} vs {self.threshold:.2f})"


def threshold_for(person: Person) -> float:
    env = os.getenv("JARVIS_VOICE_THRESHOLD", "").strip()
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    return person.threshold if person.threshold is not None else DEFAULT_THRESHOLD.get(person.backend, 0.5)


def verify(audio: np.ndarray, store: Optional[VoiceprintStore] = None) -> VoiceResult:
    """Score one utterance against everyone enrolled with the active backend."""
    t0 = time.perf_counter()
    store = store or VoiceprintStore()
    emb = get_embedder()
    people = store.for_backend(emb.name)
    if not people:
        others = sorted({p.backend for p in store.people.values()})
        hint = f" (voiceprints exist for the {', '.join(others)} backend; re-enroll)" if others else ""
        return VoiceResult(None, 0.0, 0.0, False, backend=emb.name, detail=f"nobody is enrolled{hint}")
    short = voiced_seconds(audio) < MIN_VOICED_S
    vec = emb.embed(audio)
    if vec is None:
        return VoiceResult(None, 0.0, 0.0, False, short=True, backend=emb.name,
                           seconds=time.perf_counter() - t0, detail="no speech to check")
    scored = [(p.score(vec), p) for p in people]
    score, best = max(scored, key=lambda t: t[0])
    thr = threshold_for(best)
    return VoiceResult(best.name, round(score, 3), thr, score >= thr, short=short, backend=emb.name,
                       seconds=time.perf_counter() - t0)
