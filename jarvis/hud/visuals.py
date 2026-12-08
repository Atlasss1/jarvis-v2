"""HUD visuals: Iron Man style panels Jarvis can bring up while it talks.

One visual is on screen at a time (the "stage", over the reactor). Kinds:

  title     big title card            content = subtitle text
  bullets   a list that types itself  content = list of lines (or one line per "\\n")
  svg       a diagram                 content = SVG markup, or a static file like "visuals/exo/emg_flow.svg"
  mermaid   a diagram from Mermaid    content = Mermaid source (rendered in the browser)
  chart     bar or line chart         content = {"type": "bar"|"line", "labels": [...],
                                                  "series": [{"name": ..., "values": [...]}], "unit": "Nm"}
  emg       live muscle graph         content = {"sim": bool}; the data arrives as "emg" stream events
                                      from hud/emg_live.py (Night Shift Labs Ep. 2)
  image     a picture or 3D render    content = a static file ("visuals/...") or a path inside an
                                                allowed folder (see allowed_dirs())

A *sheet* is a scripted sequence of beats (jarvis/hud/sheets/<name>.json):
  {"title": "...", "beats": [{"say": "line Jarvis speaks", "visual": {kind, title, content, caption}}, ...]}
Optional per beat: "at" (seconds from the start: wait for that cue, for syncing to a recorded
voiceover), "seconds" (how long a line takes when not speaking), "lead_in" (pause after the visual).
present() shows each beat's visual, then speaks its line (or waits about as long as it would
take to say it), so the visuals stay in step with the voice and a whole explainer films in one take.

Safety: SVG is sanitized here (no scripts, event handlers, foreignObject or external links) and
again in the browser; images are only served from allowed folders, by an id the HUD can't guess,
to a tab holding the HUD token.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .bus import bus

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
SHEETS = HERE / "sheets"
REPO = HERE.parents[1]

KINDS = ("title", "bullets", "svg", "mermaid", "chart", "image", "emg")
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".svg": "image/svg+xml"}
MAX_SVG = 200_000
WORDS_PER_SECOND = 2.6  # Jarvis's `say` pace, for timing beats when not speaking

# id -> absolute path of image files the HUD may load (filled by show()).
FILES: Dict[str, Path] = {}

_speaker: Optional[Callable[[str], None]] = None
_play_lock = threading.Lock()
_stop = threading.Event()


def set_speaker(fn: Optional[Callable[[str], None]]) -> None:
    """main.py passes Mouth.say so present() can speak each line in step with its visual."""
    global _speaker
    _speaker = fn


def allowed_dirs() -> List[Path]:
    """Folders images may come from: the HUD's static visuals, data/visuals, the exoskeleton project,
    plus anything in JARVIS_VISUAL_DIRS (colon-separated)."""
    dirs = [STATIC / "visuals", REPO / "data" / "visuals",
            Path.home() / "jarvis-nightshift" / "projects" / "exoskeleton"]
    for d in os.getenv("JARVIS_VISUAL_DIRS", "").split(":"):
        if d.strip():
            dirs.append(Path(d.strip()).expanduser())
    return [d.resolve() for d in dirs]


# ----------------------------------------------------------------- SVG safety

_BAD_ELEMENTS = re.compile(r"<\s*(script|foreignObject|iframe|object|embed|audio|video|handler|listener)\b.*?"
                           r"(<\s*/\s*\1\s*>|/>)", re.I | re.S)
_BAD_OPEN = re.compile(r"<\s*/?\s*(script|foreignObject|iframe|object|embed|audio|video|handler|listener)\b[^>]*>", re.I)
_ON_ATTR = re.compile(r"\s+on[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I)
_HREF = re.compile(r"\s+(xlink:href|href)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I)
_STYLE_URL = re.compile(r"url\(\s*['\"]?\s*(?!#)[^)]*\)", re.I)
_DOCTYPE = re.compile(r"<!(DOCTYPE|ENTITY)[^>]*>", re.I)


def sanitize_svg(svg: str) -> str:
    """Strip anything in an SVG that could run code or reach the network. Keeps in-document
    references (href="#id", url(#gradient)) so gradients, markers and <use> still work."""
    if not isinstance(svg, str) or "<svg" not in svg.lower():
        raise ValueError("not an SVG")
    if len(svg) > MAX_SVG:
        raise ValueError(f"SVG too large ({len(svg)} bytes, max {MAX_SVG})")
    s = _DOCTYPE.sub("", svg)
    s = re.sub(r"<\?xml[^>]*\?>", "", s)
    s = _BAD_ELEMENTS.sub("", s)
    s = _BAD_OPEN.sub("", s)
    s = _ON_ATTR.sub("", s)
    s = _HREF.sub(lambda m: m.group(0) if m.group(2).strip("\"' ").startswith("#") else "", s)
    s = _STYLE_URL.sub("none", s)
    s = re.sub(r"javascript\s*:", "", s, flags=re.I)
    return s.strip()


# -------------------------------------------------------------- show / hide

def _static_path(ref: str) -> Optional[Path]:
    """'visuals/exo/x.svg' -> the file under static/, if it's really there."""
    ref = ref.lstrip("/")
    if not ref.startswith("visuals/"):
        return None
    p = (STATIC / ref).resolve()
    return p if (STATIC / "visuals").resolve() in p.parents and p.is_file() else None


def _register_image(path_str: str) -> str:
    """An image file from an allowed folder -> a URL the HUD can load (/visual-file/<id>)."""
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        p = REPO / p
    p = p.resolve()
    if p.suffix.lower() not in IMAGE_TYPES:
        raise ValueError(f"not an image type I show: {p.suffix or '(none)'}")
    if not any(d == p.parent or d in p.parents for d in allowed_dirs()):
        raise ValueError("that file isn't in a folder I'm allowed to show (see JARVIS_VISUAL_DIRS)")
    if not p.is_file():
        raise ValueError(f"no such file: {p}")
    for vid, known in FILES.items():
        if known == p:
            return f"/visual-file/{vid}"
    vid = secrets.token_urlsafe(9)
    FILES[vid] = p
    return f"/visual-file/{vid}"


def build(kind: str, title: str = "", content=None, caption: str = "", duration: float = 0) -> dict:
    """Validate and normalise one visual into the event the HUD renders. Raises ValueError."""
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    v = {"id": secrets.token_hex(4), "kind": kind, "title": str(title or "")[:120],
         "caption": str(caption or "")[:300], "duration": max(0.0, min(float(duration or 0), 600.0))}
    if kind == "title":
        v["content"] = str(content or "")[:200]
    elif kind == "bullets":
        items = content if isinstance(content, list) else str(content or "").split("\n")
        v["content"] = [str(x).strip()[:160] for x in items if str(x).strip()][:8]
        if not v["content"]:
            raise ValueError("bullets need at least one line")
    elif kind == "svg":
        text = str(content or "").strip()
        if text.startswith("visuals/") or text.startswith("/visuals/"):
            p = _static_path(text)
            if not p:
                raise ValueError(f"no such static visual: {text}")
            text = p.read_text()
        v["content"] = sanitize_svg(text)
    elif kind == "mermaid":
        text = str(content or "").strip()
        if not text:
            raise ValueError("mermaid needs diagram source")
        v["content"] = text[:8000]
    elif kind == "chart":
        spec = json.loads(content) if isinstance(content, str) else dict(content or {})
        labels = [str(x)[:24] for x in spec.get("labels", [])][:24]
        series = []
        for s in spec.get("series", [])[:4]:
            vals = [float(x) for x in s.get("values", [])][: len(labels)]
            if len(vals) != len(labels):
                raise ValueError("each series needs one value per label")
            series.append({"name": str(s.get("name", ""))[:40], "values": vals})
        if not labels or not series:
            raise ValueError("chart needs labels and at least one series")
        v["content"] = {"type": "line" if spec.get("type") == "line" else "bar", "labels": labels,
                        "series": series, "unit": str(spec.get("unit", ""))[:12],
                        "y_label": str(spec.get("y_label", ""))[:40]}
    elif kind == "emg":
        spec = content if isinstance(content, dict) else {}
        v["content"] = {"sim": bool(spec.get("sim"))}
    elif kind == "image":
        ref = str(content or "").strip()
        if _static_path(ref):
            v["content"] = "/" + ref.lstrip("/")
        else:
            v["content"] = _register_image(ref)
    return v


def show(kind: str, title: str = "", content=None, caption: str = "", duration: float = 0) -> dict:
    v = build(kind, title, content, caption, duration)
    bus.visual(v)
    return v


def hide() -> None:
    bus.visual(None)


# ------------------------------------------------------------------ sheets

def list_sheets() -> List[str]:
    return sorted(p.stem for p in SHEETS.glob("*.json"))


def load_sheet(name: str) -> dict:
    name = re.sub(r"[^a-z0-9_\-]", "", (name or "").lower().replace(" ", "_"))
    path = SHEETS / f"{name}.json"
    if not name or not path.is_file():
        raise ValueError(f"no sheet called {name!r}. Sheets: {', '.join(list_sheets()) or 'none'}")
    sheet = json.loads(path.read_text())
    beats = sheet.get("beats") or []
    if not beats:
        raise ValueError(f"sheet {name} has no beats")
    for i, b in enumerate(beats, 1):
        if not b.get("say") and not b.get("visual"):
            raise ValueError(f"beat {i} needs 'say' or 'visual'")
        if b.get("visual"):
            build(**b["visual"])  # validate now, not halfway through filming
        if b.get("at") is not None and not isinstance(b["at"], (int, float)):
            raise ValueError(f"beat {i}: 'at' must be a number of seconds")
    sheet["name"] = name
    return sheet


def beat_seconds(text: str, wps: float = WORDS_PER_SECOND) -> float:
    return max(2.0, len(text.split()) / wps + 0.4)


def stop() -> None:
    """Stop a running presentation after the current line."""
    _stop.set()


def present(name: str, speak: bool = True, speaker: Optional[Callable[[str], None]] = None,
            sleep: Callable[[float], None] = time.sleep, lead_in: float = 0.6, hold_end: float = 2.5,
            clock: Callable[[], float] = time.monotonic) -> str:
    """Play a sheet: for each beat, show its visual, then say its line (blocking) or wait the
    time it would take. Returns a short summary for Jarvis."""
    sheet = load_sheet(name)
    say = speaker or _speaker
    if speak and say is None:
        speak = False  # no voice available (tests, night shift): time the beats instead
    if not _play_lock.acquire(blocking=False):
        return "A presentation is already playing."
    _stop.clear()
    shown = 0
    try:
        bus.message("jarvis", f"(presenting: {sheet.get('title', name)})", kind="visuals")
        start = clock()
        for b in sheet["beats"]:
            if _stop.is_set():
                break
            if b.get("at") is not None:  # absolute cue (seconds from the start), e.g. to match a recorded voiceover
                wait = float(b["at"]) - (clock() - start)
                if wait > 0:
                    sleep(wait)
            if b.get("visual"):
                show(**b["visual"])
                shown += 1
                sleep(float(b.get("lead_in", lead_in)))  # let the panel animate in before the words
            line = b.get("say", "")
            if line:
                bus.message("jarvis", line, kind="visuals")  # shows under the reactor: subtitles for filming
                if speak:
                    t0 = clock()
                    say(line)
                    # a muted voice (--mute) returns at once: keep the beat at a natural pace anyway
                    short = beat_seconds(line) - (clock() - t0)
                    if short > 0.5 * beat_seconds(line):
                        sleep(short)
                else:
                    sleep(float(b.get("seconds", beat_seconds(line))))
            elif b.get("seconds"):
                sleep(float(b["seconds"]))
        sleep(hold_end)
        hide()
    finally:
        _play_lock.release()
    stopped = " (stopped early)" if _stop.is_set() else ""
    return (f"Presented '{sheet.get('title', name)}': {shown} visuals, {len(sheet['beats'])} beats{stopped}. "
            "The lines were already spoken; just say a short closing line, don't repeat the script.")
