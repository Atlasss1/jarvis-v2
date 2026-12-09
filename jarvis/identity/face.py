"""Face gate: is an enrolled person's face in front of the Mac right now?

A webcam frame is grabbed with PyAV (same capture code as the `look` tool), kept in memory, and piped as
JPEG to data/bin/jarvis-face (Apple Vision: find faces, describe each as a feature vector). Only the
vectors of enrollment photos are saved (data/faceprints.json); check frames are never written anywhere.
The camera light comes on for about a second per check; a match is reused for JARVIS_FACE_FRESH seconds
(default 20) so back-and-forth conversation doesn't keep reopening the camera.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np

from .voiceprint import DATA, cosine

STORE = DATA / "faceprints.json"
DEFAULT_THRESHOLD = 0.80   # cosine on Vision feature prints; calibrated per person at enrollment
MIN_FACE = 0.08            # ignore faces smaller than this fraction of the frame width (across the room)


def _helper() -> Path:
    from ..native import build
    return build("jarvis_face")


def analyze(image: bytes = b"", path: str = "") -> dict:
    """Run the Vision helper on JPEG/PNG bytes (memory) or a photo file. Returns its JSON."""
    env = {**os.environ}
    p = subprocess.run([str(_helper()), "analyze", path or "-"], input=None if path else image,
                       capture_output=True, timeout=20, env=env)
    out = p.stdout.decode(errors="ignore").strip().splitlines()
    data = json.loads(out[-1]) if out else {"error": p.stderr.decode(errors="ignore")[-300:]}
    if data.get("error"):
        raise RuntimeError(data["error"])
    return data


def face_vectors(result: dict) -> List[np.ndarray]:
    """Feature vectors of usable faces (big enough, roughly facing the camera), largest first."""
    faces = [f for f in result.get("faces", []) if f.get("print") and f["box"][2] >= MIN_FACE
             and abs(f.get("yaw", 0)) < 0.9]
    faces.sort(key=lambda f: -f["box"][2])
    return [np.asarray(f["print"], np.float32) for f in faces]


class FaceprintStore:
    def __init__(self, path: Path = STORE):
        self.path = Path(path)
        self.people: Dict[str, dict] = {}
        if self.path.exists():
            self.people = json.loads(self.path.read_text()).get("people", {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"note": "Face feature vectors only (no pictures). Delete to forget everyone.",
                                   "people": self.people}))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def enroll(self, name: str, vectors: List[np.ndarray]) -> dict:
        if len(vectors) < 2:
            raise ValueError("Need at least 2 photos with one clear face each (3-5 is better).")
        e = np.asarray(vectors, np.float32)
        self_scores = [cosine(e[i], np.delete(e, i, 0).mean(0)) for i in range(len(e))] if len(e) > 2 else [0.9]
        thr = float(np.clip(min(self_scores) - 0.08, 0.55, 0.92))
        self.people[name] = {"vectors": [[round(float(x), 5) for x in v] for v in e], "threshold": round(thr, 3),
                             "enrolled": time.strftime("%Y-%m-%d %H:%M")}
        self.save()
        return self.people[name]

    def match(self, vectors: List[np.ndarray]) -> "FaceResult":
        if not self.people:
            return FaceResult(None, 0.0, 0.0, False, detail="nobody's face is enrolled")
        if not vectors:
            return FaceResult(None, 0.0, 0.0, False, detail="no face in view")
        best = (0.0, None, DEFAULT_THRESHOLD)
        for v in vectors:
            for name, p in self.people.items():
                c = np.asarray(p["vectors"], np.float32).mean(0)
                s = cosine(v, c)
                if s > best[0]:
                    best = (s, name, _threshold(p))
        s, name, thr = best
        return FaceResult(name, round(s, 3), thr, s >= thr)


def _threshold(p: dict) -> float:
    env = os.getenv("JARVIS_FACE_THRESHOLD", "").strip()
    try:
        return float(env) if env else float(p.get("threshold", DEFAULT_THRESHOLD))
    except ValueError:
        return float(p.get("threshold", DEFAULT_THRESHOLD))


@dataclass
class FaceResult:
    name: Optional[str]
    score: float
    threshold: float
    ok: bool
    cached: bool = False
    seconds: float = 0.0
    detail: str = ""

    def describe(self) -> str:
        if self.detail:
            return self.detail
        tag = " (recent)" if self.cached else ""
        return f"face {'matches' if self.ok else 'does not match'} {self.name} ({self.score:.2f} vs {self.threshold:.2f}){tag}"


def webcam_jpeg(warmup: float = 0.5) -> bytes:
    """One webcam frame as JPEG bytes, in memory only. Reuses the look tool's capture code."""
    from ..tools import vision

    idx, _name = vision.pick_camera(vision.list_cameras(), os.getenv("JARVIS_CAMERA_DEVICE", ""))
    container = vision._open(idx)
    try:
        frame = vision.grab_frame(container, warmup=warmup)
    finally:
        container.close()
    return vision.encode_jpeg(frame, long_side=960)


class FaceChecker:
    """check() -> FaceResult, reusing a recent match for `fresh` seconds."""

    def __init__(self, store: Optional[FaceprintStore] = None, grab: Optional[Callable[[], bytes]] = None,
                 fresh: Optional[float] = None, clock: Callable[[], float] = time.time):
        self.store = store or FaceprintStore()
        self.grab = grab or webcam_jpeg
        self.fresh = float(os.getenv("JARVIS_FACE_FRESH", "20")) if fresh is None else fresh
        self.clock = clock
        self.last_ok: Optional[FaceResult] = None
        self.last_ok_at = 0.0

    def check(self) -> FaceResult:
        t0 = time.perf_counter()
        if self.last_ok and self.clock() - self.last_ok_at < self.fresh:
            r = self.last_ok
            return FaceResult(r.name, r.score, r.threshold, True, cached=True)
        try:
            r = self.store.match(face_vectors(analyze(self.grab())))
        except Exception as e:  # camera busy, permission missing, helper failed: treat as "not seen"
            r = FaceResult(None, 0.0, 0.0, False, detail=f"camera check failed: {e}"[:200])
        r.seconds = time.perf_counter() - t0
        if r.ok:
            self.last_ok, self.last_ok_at = r, self.clock()
        return r
