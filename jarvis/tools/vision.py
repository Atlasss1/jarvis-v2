"""Eyes: a webcam snapshot, taken only when the user asks, handed to Claude as a picture.

Off unless JARVIS_CAMERA=on in .env. Capture uses FFmpeg's AVFoundation input through PyAV,
which faster-whisper already installs, so there's nothing extra to install. The camera's
green light comes on for the second or so it's open, a shutter sound plays, and the picture
stays in memory only (unless JARVIS_CAMERA_SAVE=on keeps the latest one in data/camera/).

Safeguards: the tool isn't in the night shift / routine tool set, so only the live
conversation can use it; its description tells Claude to use it only on an explicit request;
and there's a hard limit of a few snapshots per minute.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Tuple

from .registry import Image, tool

SHUTTER = "/System/Library/Components/CoreAudio.component/Contents/SharedSupport/SystemSounds/system/Shutter.aif"
MAX_PER_MINUTE = 4
WIDTH = 1280            # long side sent to Claude; plenty to describe a room, cheap in tokens
WARMUP_SECONDS = 1.2    # let auto-exposure settle; the first frames are usually dark
TIMEOUT_SECONDS = 12

_recent: List[float] = []
_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv("JARVIS_CAMERA", "off").strip().lower() in {"on", "1", "true", "yes"}


def _save_enabled() -> bool:
    return os.getenv("JARVIS_CAMERA_SAVE", "off").strip().lower() in {"on", "1", "true", "yes"}


# ------------------------------------------------------------------ devices
def list_cameras() -> List[Tuple[int, str]]:
    """Video devices AVFoundation knows about, as (index, name). Includes screens ("Capture screen 0")."""
    import av
    import av.logging

    with av.logging.Capture() as logs:
        try:
            av.open("", format="avfoundation", options={"list_devices": "true"})
        except Exception:
            pass  # listing always "fails"; the list is in the log
    devices, section = [], None
    for _level, _name, line in logs:
        if "video devices" in line:
            section = "video"
        elif "audio devices" in line:
            section = "audio"
        elif section == "video":
            m = re.search(r"\[(\d+)\]\s*(.+)", line)
            if m:
                devices.append((int(m.group(1)), m.group(2).strip()))
    return devices


def pick_camera(devices: List[Tuple[int, str]], wanted: str = "") -> Tuple[int, str]:
    """JARVIS_CAMERA_DEVICE (an index or part of a name) if set, else the built-in camera.
    Never picks a screen capture device, and only picks an iPhone (Continuity Camera) if nothing else exists."""
    cams = [(i, n) for i, n in devices if not n.lower().startswith("capture screen")]
    if not cams:
        raise RuntimeError("No camera found. If this Mac has one, make sure Terminal is allowed under "
                           "System Settings › Privacy & Security › Camera, and that no other app is holding it.")
    wanted = wanted.strip()
    if wanted:
        for i, n in cams:
            if wanted == str(i) or wanted.lower() in n.lower():
                return i, n
        raise RuntimeError(f"No camera matching {wanted!r}. Cameras: " + ", ".join(n for _, n in cams))

    def rank(dev):
        n = dev[1].lower()
        if "facetime" in n or "built-in" in n:
            return 0
        if "iphone" in n or "desk view" in n or "ipad" in n:
            return 2
        return 1
    return sorted(cams, key=rank)[0]


# ------------------------------------------------------------------ capture
# FFmpeg's avfoundation input fails outright if the frame rate or size isn't one the camera
# offers (it fixes up the pixel format by itself), so try a few common modes.
_MODES = [
    {"framerate": "30", "video_size": "1280x720"},
    {"framerate": "30", "video_size": "1920x1080"},
    {"framerate": "30"},
    {"framerate": "15"},
    {"framerate": "25"},
    {},
]


def _open(index: int):
    import av
    import av.logging

    errors = []
    for mode in _MODES:
        with av.logging.Capture() as logs:
            try:
                return av.open(f"{index}:none", format="avfoundation", options=dict(mode))
            except Exception as e:
                hint = " ".join(line.strip() for _l, _n, line in logs)[-300:]
                errors.append(f"{mode or 'defaults'}: {e} {hint}".strip())
    raise RuntimeError(_permission_hint(" | ".join(errors)))


def _permission_hint(detail: str) -> str:
    return ("Couldn't open the camera. If macOS hasn't been asked yet, run "
            "`.venv/bin/python -m jarvis --camera-test` in Terminal and allow camera access; otherwise "
            "turn on Terminal under System Settings › Privacy & Security › Camera. Details: " + detail)


def grab_frame(container, warmup: float = WARMUP_SECONDS):
    """Read frames for `warmup` seconds (exposure settles) and return the last one."""
    start, last = time.time(), None
    for frame in container.decode(video=0):
        last = frame
        if time.time() - start >= warmup:
            break
    if last is None:
        raise RuntimeError("The camera opened but sent no picture.")
    return last


def encode_jpeg(frame, long_side: int = WIDTH, quality: int = 4) -> bytes:
    """VideoFrame -> JPEG bytes with PyAV's MJPEG encoder (no Pillow needed). quality: 2 best … 31 worst."""
    import av

    w, h = frame.width, frame.height
    scale = min(1.0, long_side / max(w, h))
    w, h = max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)
    enc = av.CodecContext.create("mjpeg", "w")
    enc.width, enc.height, enc.pix_fmt = w, h, "yuvj420p"
    enc.time_base = Fraction(1, 30)
    enc.options = {"qmin": str(quality), "qmax": str(quality)}
    out = frame.reformat(width=w, height=h, format="yuvj420p")
    out.pts = None
    packets = list(enc.encode(out)) + list(enc.encode(None))
    if not packets:
        raise RuntimeError("Couldn't encode the snapshot.")
    return bytes(packets[0])


def capture(device: str = "", timeout: float = TIMEOUT_SECONDS) -> Tuple[bytes, str]:
    """Take one snapshot. Returns (jpeg bytes, camera name). Raises with a readable message on failure."""
    result: dict = {}

    def work():
        try:
            index, name = pick_camera(list_cameras(), device or os.getenv("JARVIS_CAMERA_DEVICE", ""))
            container = _open(index)
            try:
                result["jpeg"] = encode_jpeg(grab_frame(container))
                result["name"] = name
            finally:
                container.close()
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=work, name="camera", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise RuntimeError("The camera didn't respond in time. Another app may be using it.")
    if "error" in result:
        raise result["error"]
    return result["jpeg"], result["name"]


def _rate_ok() -> bool:
    now = time.time()
    with _lock:
        _recent[:] = [t for t in _recent if now - t < 60]
        if len(_recent) >= MAX_PER_MINUTE:
            return False
        _recent.append(now)
        return True


def _keep(jpeg: bytes) -> Optional[Path]:
    if not _save_enabled():
        return None
    from .memory import DATA
    folder = Path(DATA) / "camera"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "last.jpg"
    path.write_bytes(jpeg)
    return path


# ------------------------------------------------------------------ the tool
@tool("Take a photo with the Mac's webcam and look at it, to describe the room, see what the user is "
      "holding or wearing, read something they hold up, and so on. ONLY use this when the user explicitly "
      "asks you to look or see in their current request (e.g. 'what do you see', 'take a look', 'how do I "
      "look'). Never use it on your own initiative, to check whether someone is there, or for automations. "
      "Describe what you see naturally and briefly; don't mention image quality unless it matters.",
      {"request": {"type": "string", "description": "The user's words asking you to look, quoted"}})
def look(request: str) -> object:
    from .registry import remote_turn
    if remote_turn() and os.getenv("JARVIS_DISCORD_CAMERA", "off").strip().lower() not in {"on", "1", "true", "yes"}:
        return ("The webcam can't be used for requests that come from Discord, so nobody at home is watched "
                "remotely. The user can allow it with JARVIS_DISCORD_CAMERA=on in .env.")
    if not enabled():
        return ("The camera is turned off. To turn it on, the user adds JARVIS_CAMERA=on to Jarvis's .env "
                "file and restarts Jarvis (setup steps are in the README under Camera).")
    if not request.strip():
        return "Only look when the user asks you to; quote their request."
    if not _rate_ok():
        return f"That's already {MAX_PER_MINUTE} snapshots in the last minute; wait a moment before looking again."
    if os.path.exists(SHUTTER):
        subprocess.Popen(["afplay", SHUTTER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    jpeg, name = capture()
    saved = _keep(jpeg)
    try:
        from ..hud import bus
        bus.tool("camera", {"camera": name, "bytes": len(jpeg), **({"saved": str(saved)} if saved else {})})
    except Exception:
        pass
    return Image(jpeg, "image/jpeg", f"Snapshot from {name}, taken just now.")


def camera_test() -> str:
    """For `python -m jarvis --camera-test`: list cameras, take one picture, save it. Triggers macOS's permission prompt."""
    lines = ["Cameras: " + (", ".join(f"[{i}] {n}" for i, n in list_cameras()) or "none found")]
    jpeg, name = capture(timeout=120)  # long enough to answer macOS's permission dialog
    from .memory import DATA
    path = Path(DATA) / "camera-test.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(jpeg)
    lines.append(f"Took a {len(jpeg) // 1024} KB snapshot with {name}: {path}")
    lines.append("Open it with:  open " + str(path))
    return "\n".join(lines)
