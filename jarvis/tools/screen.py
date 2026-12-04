"""Screen control: see the screen, click, scroll, type and press keys, only when the user asks.

Off unless JARVIS_SCREEN_CONTROL=on (or `--screen-control`, or the user says "turn on screen control",
which asks for approval first). Setup and the permissions macOS needs: docs/GUIDE.md › Screen control,
and `python -m jarvis --screen-test`.

The safety rules are enforced here, in code, not left to the model's good intentions (an idea taken from
jarvis-v1's "Scoped desktop control: the boundary is code, not intention"):

* Nothing happens without approval. Every batch of actions is shown to the user (on screen and out loud)
  and runs only after a yes. A click that looks like it submits, sends, buys, applies, posts or deletes,
  and a Return key outside a multi-line text box, needs a second yes for that exact step.
* It never types passwords or payment details: it refuses to type into password fields (macOS marks them
  as secure), into fields labelled like card numbers, CVV, PINs, bank or social security numbers, and it
  refuses text that looks like a card number or one of Jarvis's own API keys.
* Some apps are off limits whatever the model asks: terminals (typing there would reach the shell and skip
  run_shell's approval), password managers and Keychain, System Settings (that's where permissions live),
  and script runners. JARVIS_SCREEN_APPS can narrow it further to a list of apps.
* Every action checks that the app it was approved for is still in front, and a click checks that the spot
  belongs to that app (not the Dock, a notification or another window). Coordinates come from a screenshot
  taken this turn, and must be inside it.
* Hard limits per request: MAX_SEQUENCES batches, MAX_ACTIONS actions in total, MAX_PER_SEQUENCE per batch.
* While it's in control, a red border and banner show on screen (and on the HUD, with a Stop button).
  Moving the mouse yourself stops it at once, for the rest of that request.
* An audit log of every action, allowed or refused, goes to data/screen_actions.log (typed text is logged
  by length only).
* Not in the night shift or routine tool set, so only the live conversation can use it.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .registry import Image, confirm, remote_turn, tool

# ------------------------------------------------------------------ limits
MAX_SEQUENCES = 12          # approved batches per request
MAX_ACTIONS = 60            # actions per request, all batches together
MAX_PER_SEQUENCE = 15       # actions in one batch
MAX_TYPE_CHARS = 500
SHOTS_PER_MINUTE = 20
LONG_SIDE = 1280            # screenshots are scaled so the long side is at most this (cheap, and plenty to read)
SCROLL_PX = 60              # one scroll "notch"
MOVED_TOLERANCE = 25        # points the cursor may drift before we decide the user grabbed the mouse
STEP_PAUSE = 0.15

ROOT = Path(__file__).resolve().parents[2]
AUDIT_LOG = ROOT / "data" / "screen_actions.log"


class ScreenError(RuntimeError):
    """Something refused or failed; the message is meant to be read back to the model and the user."""


# ------------------------------------------------------------------ on / off
_runtime: Optional[bool] = None  # set by --screen-control or the voice toggle; None = use the .env setting


def enabled() -> bool:
    if _runtime is not None:
        return _runtime
    return os.getenv("JARVIS_SCREEN_CONTROL", "off").strip().lower() in {"on", "1", "true", "yes"}


def set_enabled(on: Optional[bool]) -> None:
    global _runtime
    _runtime = on
    if not on:
        overlay.stop()


def auto_approve() -> bool:
    """Ordinary clicks, scrolls and typing run without a batch approval; risky clicks and keys
    (submit, send, buy, apply, delete, Return) are still confirmed one by one in run_steps.
    Never for a request that came from Discord: every batch is approved there by the owner."""
    if remote_turn():
        return False
    return os.getenv("JARVIS_SCREEN_AUTO_APPROVE", "on").strip().lower() in {"on", "1", "true", "yes"}


OFF_MESSAGE = ("Screen control is turned off. The user can turn it on by saying \"turn on screen control\", "
               "by adding JARVIS_SCREEN_CONTROL=on to Jarvis's .env file, or with --screen-control. "
               "Setup steps are in docs/GUIDE.md under Screen control.")


# ------------------------------------------------------------------ which apps
# Matched as substrings of the app's name and bundle id, ignoring case, spaces and punctuation.
NEVER_APPS = (
    # Typing into a terminal reaches the shell while skipping run_shell's approval and plain-English summary.
    "terminal", "iterm", "warp", "alacritty", "kitty", "ghostty", "wezterm", "tabby",
    # Credentials.
    "1password", "keychain", "bitwarden", "lastpass", "dashlane", "passwords", "enpass", "keepassxc",
    # Where macOS permissions (including this one) are granted.
    "systemsettings", "systempreferences",
    # Things that run code.
    "scripteditor", "automator", "shortcuts",
    # Money.
    "paypal", "venmo", "cashapp", "coinbase", "robinhood", "quicken", "quickbooks",
)
HUD_TITLE = "jarvis hud"  # the dashboard has Approve buttons; never let screen control near them


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def denied_reason(name: str, bundle: str = "") -> str:
    """Why an app may not be driven, or "" if it may."""
    key = _norm(name) + " " + _norm(bundle)
    for bad in NEVER_APPS:
        if bad in key:
            return (f"{name or bundle} is off limits for screen control (terminals, password managers, System "
                    "Settings, script runners and money apps always are). Use run_shell or ask the user to do it.")
    allow = [a.strip() for a in os.getenv("JARVIS_SCREEN_APPS", "").split(",") if a.strip()]
    if allow and _norm(name) not in {_norm(a) for a in allow} and bundle not in allow:
        return f"{name} isn't in JARVIS_SCREEN_APPS ({', '.join(allow)}), so I can't drive it."
    return ""


def same_app(wanted: str, front: dict) -> bool:
    w = _norm(wanted)
    return bool(w) and w in {_norm(front.get("name", "")), _norm(front.get("bundle", ""))}


# ------------------------------------------------------------------ what may be typed or clicked
SENSITIVE_FIELD = re.compile(
    r"pass ?(word|code|phrase)|\bpin\b|card ?(number|no\b|#)|credit ?card|debit ?card|\bcvv2?\b|\bcvc\b|\bcsc\b|"
    r"security code|expir(y|ation) date|\bexp\.? ?date|routing|account (number|no\b|#)|\biban\b|swift code|"
    r"social security|\bssn\b|\bbank\b|one[- ]time (code|password)|\botp\b|2fa|verification code",
    re.IGNORECASE)
RISKY_CLICK = re.compile(
    r"\b(submit|send|buy|purchase|pay|payment|checkout|check out|place (my |your )?order|order now|apply|"
    r"confirm|post|publish|donate|subscribe|transfer|delete|remove account|agree|sign up|sign and|"
    r"complete (order|purchase|booking)|book now|reserve|withdraw|deposit|share)\b",
    re.IGNORECASE)
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
CLICKABLE_ROLES = {"AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXCheckBox",
                   "AXRadioButton", "AXMenuBarItem", "AXTab", "AXDisclosureTriangle"}
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASS\b", re.IGNORECASE)


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total, alt = total + d, not alt
    return total % 10 == 0


def looks_like_card(text: str) -> bool:
    for run in re.findall(r"(?:\d[ -]?){13,19}", text):
        digits = re.sub(r"\D", "", run)
        if 13 <= len(digits) <= 19 and luhn_ok(digits):
            return True
    return False


def looks_like_secret(text: str) -> bool:
    if re.search(r"\b(sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|xox[bap]-[A-Za-z0-9-]{10,})", text):
        return True
    for k, v in os.environ.items():
        if SECRET_ENV.search(k) and len(v) >= 8 and v in text:
            return True
    return False


def text_refusal(text: str) -> str:
    if looks_like_card(text):
        return "That text looks like a payment card number. I never type payment details; the user has to type those."
    if looks_like_secret(text):
        return "That text looks like a password, API key or token. I never type those; the user has to."
    return ""


def _words(d: dict) -> str:
    return " ".join(str(d.get(k, "")) for k in ("title", "description", "value", "label", "placeholder",
                                                   "help", "identifier") if d.get(k))


def field_refusal(chain: List[dict], target: str) -> str:
    """Why typing into the focused element isn't allowed, or ""."""
    if SENSITIVE_FIELD.search(target or ""):
        return (f"\"{target}\" sounds like a password or payment field. I never type passwords or payment "
                "details; ask the user to type it themselves.")
    if not chain:
        return ("I can't tell which field has the keyboard focus, so I won't type blind. Click the field first, "
                "or ask the user to type it.")
    el = chain[0]
    if el.get("secure"):
        return "The focused field is a password field. I never type passwords; ask the user to type it."
    if SENSITIVE_FIELD.search(_words(el)):
        return (f"The focused field (\"{_words(el)[:60]}\") looks like a password or payment field. "
                "I never type those; ask the user to type it.")
    if el.get("role") not in TEXT_ROLES and not el.get("editable"):
        return (f"The focused element is a {el.get('role_description') or el.get('role') or 'non-text element'}, "
                "not a text field, so typing there could trigger shortcuts. Click the text field first.")
    return ""


def click_target(chain: List[dict]) -> List[dict]:
    """The element under the point plus parents up to the first button or link (the thing a click presses)."""
    out = []
    for d in chain:
        out.append(d)
        if d.get("role") in CLICKABLE_ROLES:
            break
    else:
        return chain[:1]
    return out


def risky_click(chain: List[dict], target: str) -> str:
    """If clicking here looks like submit/send/buy/apply/delete, the words that say so; else ""."""
    texts = [target] + [_words(d) for d in click_target(chain)]
    for t in texts:
        m = RISKY_CLICK.search(t or "")
        if m:
            return (t or "").strip()[:80]
    return ""


# ------------------------------------------------------------------ keys
MODS = {"cmd": 0x100000, "command": 0x100000, "shift": 0x20000, "option": 0x80000, "alt": 0x80000,
        "opt": 0x80000, "ctrl": 0x40000, "control": 0x40000, "fn": 0x800000}
KEYCODES: Dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
    "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34,
    "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46,
    ".": 47, "`": 50,
    "return": 36, "enter": 76, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53,
    "esc": 53, "forwarddelete": 117, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101,
    "f10": 109, "f11": 103, "f12": 111,
}
ALIASES = {"plus": "=", "minus": "-", "comma": ",", "period": ".", "slash": "/", "backslash": "\\",
           "semicolon": ";", "quote": "'", "backtick": "`", "spacebar": "space", "arrowleft": "left",
           "arrowright": "right", "arrowup": "up", "arrowdown": "down", "del": "delete", "pgup": "pageup",
           "pgdn": "pagedown", "pagedn": "pagedown"}
# Combos that switch apps, open launchers, log out, lock, force quit or take over the session.
BLOCKED_COMBOS = {
    frozenset({"cmd", "tab"}), frozenset({"cmd", "shift", "tab"}), frozenset({"cmd", "`"}),
    frozenset({"cmd", "space"}), frozenset({"ctrl", "space"}), frozenset({"cmd", "option", "space"}),
    frozenset({"cmd", "option", "escape"}), frozenset({"cmd", "shift", "q"}),
    frozenset({"cmd", "option", "shift", "q"}), frozenset({"ctrl", "cmd", "q"}),
    frozenset({"cmd", "option", "d"}), frozenset({"ctrl", "up"}), frozenset({"ctrl", "down"}),
    frozenset({"ctrl", "left"}), frozenset({"ctrl", "right"}), frozenset({"cmd", "h"}),
    frozenset({"cmd", "option", "h"}), frozenset({"cmd", "m"}),
}
_CANON_MOD = {"command": "cmd", "alt": "option", "opt": "option", "control": "ctrl"}


def parse_keys(combo: str) -> Tuple[int, int, frozenset, str]:
    """'cmd+shift+t' -> (keycode, CGEventFlags, the set of parts, the key). Raises ScreenError."""
    parts = [p for p in re.split(r"[+\s]+", (combo or "").strip().lower()) if p]
    if not parts:
        raise ScreenError("No key given. Use names like return, tab, escape, cmd+a, cmd+shift+t.")
    *mods, key = parts
    key = ALIASES.get(key, key)
    if key not in KEYCODES:
        raise ScreenError(f"Unknown key {key!r}. Letters, digits, punctuation, return, enter, tab, space, delete, "
                          "escape, arrows, home, end, pageup, pagedown and f1 to f12 work; type text with a type step.")
    flags, canon = 0, set()
    for m in mods:
        if m not in MODS:
            raise ScreenError(f"Unknown modifier {m!r}. Use cmd, shift, option and ctrl.")
        flags |= MODS[m]
        canon.add(_CANON_MOD.get(m, m))
    canon_key = "escape" if key == "esc" else key
    combo_set = frozenset(canon | {canon_key})
    if combo_set in BLOCKED_COMBOS:
        raise ScreenError(f"{'+'.join(parts)} switches apps, opens a launcher or affects the whole session, "
                          "so screen control can't press it. Use open_app to switch apps.")
    return KEYCODES[key], flags, combo_set, key


def is_search_field(el: dict) -> bool:
    return (el.get("role") == "AXSearchField" or el.get("subrole") == "AXSearchField"
            or (el.get("role") in ("AXTextField", "AXComboBox") and "search" in _words(el).lower()))


def key_may_submit(key: str, mods: frozenset, focused: List[dict]) -> str:
    """Return/Enter can submit a form or send a message (even in a multi-line box: chat apps send on Return),
    so it always needs its own yes, except plain Return in a search box. Space on a submit-like button too."""
    el = focused[0] if focused else {}
    if key in ("return", "enter"):
        if is_search_field(el) and not (mods & {"cmd", "ctrl", "option", "shift"}):
            return ""
        return "pressing " + "+".join(sorted(mods - {key}) + [key]) + " can submit or send what's on screen"
    if key == "space" and el.get("role") in CLICKABLE_ROLES:
        hit = risky_click(focused, "")
        if hit:
            return f"pressing space on \"{hit}\""
    return ""


# ------------------------------------------------------------------ the native helper
class Helper:
    """Runs jarvis/native/jarvis_screen.swift (compiled on first use). Tests swap this out."""

    def __init__(self):
        self._bin: Optional[Path] = None

    def path(self) -> Path:
        if self._bin is None:
            from .. import native
            self._bin = native.build("jarvis_screen")
        return self._bin

    def call(self, *args, stdin: Optional[str] = None, timeout: float = 20) -> dict:
        p = subprocess.run([str(self.path()), *[str(a) for a in args]], input=stdin if stdin is not None else "",
                           capture_output=True, text=True, timeout=timeout)
        lines = (p.stdout or "").strip().splitlines()
        try:
            data = json.loads(lines[-1])
        except (IndexError, ValueError):
            raise ScreenError((p.stderr or "").strip()[-300:] or f"jarvis-screen {args[:1]} failed")
        if not data.get("ok"):
            msg = data.get("error") or "jarvis-screen failed."
            raise ScreenError(msg + (PERMISSION_HELP if p.returncode == 2 else ""))
        return data

    def overlay(self, text: str) -> subprocess.Popen:
        return subprocess.Popen([str(self.path()), "overlay", text], stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)


helper = Helper()

PERMISSION_HELP = (
    " To fix it: open System Settings › Privacy & Security › Accessibility and turn on Terminal (the app "
    "Jarvis runs in), and under Privacy & Security › Screen & System Audio Recording turn on Terminal too. "
    "Then quit Terminal completely and start Jarvis again. `python -m jarvis --screen-test` checks it.")


class Overlay:
    """The red border and banner shown while Jarvis is in control. Goes away if Jarvis quits (stdin closes)."""

    def __init__(self):
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def show(self, text: str) -> None:
        with self._lock:
            try:
                if self.proc and self.proc.poll() is None:
                    self.proc.stdin.write(text.replace("\n", " ") + "\n")
                    self.proc.stdin.flush()
                else:
                    self.proc = helper.overlay(text)
            except Exception:
                self.proc = None  # the HUD banner and the approvals still show; don't fail the action over it
        _hud(True, text)

    def pid(self) -> Optional[int]:
        p = self.proc
        return p.pid if p is not None and getattr(p, "pid", None) else None

    def stop(self) -> None:
        with self._lock:
            p, self.proc = self.proc, None
        if p:
            try:
                p.stdin.close()
                p.wait(timeout=2)
            except Exception:
                p.kill()
        try:
            active = _bus().screen is not None
        except Exception:
            active = False
        if p or active:
            _hud(False, "")


overlay = Overlay()


def _hud(active: bool, text: str) -> None:
    try:
        _bus().screen_status(active, text)
    except Exception:
        pass


def _bus():
    from ..hud.bus import bus
    return bus


# ------------------------------------------------------------------ per-request state
@dataclass
class Turn:
    sequences: int = 0
    actions: int = 0
    halted: str = ""                 # set when the user takes over or declines; nothing more this request
    shot: Optional[dict] = None      # size and scale of the last screenshot


@dataclass
class _State:
    turn: Turn = field(default_factory=Turn)
    shots: List[float] = field(default_factory=list)


_state = _State()
_lock = threading.RLock()


def begin_turn() -> None:
    """Called by the brain at the start of each user request: fresh limits."""
    with _lock:
        prev = _state.turn.shot
        _state.turn = Turn()
        # Keep a fresh screenshot from the last request so a quick "go" doesn't need another look.
        if prev and time.time() - prev.get("taken", 0) < 60:
            _state.turn.shot = prev


def end_turn() -> None:
    """Called when the reply is done: take the 'in control' sign down."""
    overlay.stop()


# ------------------------------------------------------------------ audit
def audit(event: str, **fields) -> None:
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a") as f:
            f.write(json.dumps({"when": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields}) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ screenshots
def _rate_ok() -> bool:
    now = time.time()
    with _lock:
        _state.shots[:] = [t for t in _state.shots if now - t < 60]
        if len(_state.shots) >= SHOTS_PER_MINUTE:
            return False
        _state.shots.append(now)
        return True


def _sips_size(path: str) -> Tuple[int, int]:
    out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
                         capture_output=True, text=True, timeout=20).stdout
    w = re.search(r"pixelWidth:\s*(\d+)", out)
    h = re.search(r"pixelHeight:\s*(\d+)", out)
    if not (w and h):
        raise ScreenError("Couldn't read the screenshot's size.")
    return int(w.group(1)), int(h.group(1))


def capture(status: Optional[dict] = None) -> Tuple[bytes, dict]:
    """Screenshot of the main display, scaled down. Returns (jpeg, info) where info maps image pixels to
    screen points: screen_x = x * info['sx']."""
    status = status or helper.call("status")
    if not status.get("screen_recording"):
        raise ScreenError("macOS hasn't given Jarvis Screen Recording permission, so a screenshot would only "
                          "show the wallpaper." + PERMISSION_HELP)
    disp = status.get("display") or {}
    dw, dh = float(disp.get("width") or 0), float(disp.get("height") or 0)
    if dw <= 0 or dh <= 0:
        raise ScreenError("Couldn't find the main display.")
    with tempfile.TemporaryDirectory(prefix="jarvis-screen-") as tmp:
        raw, small = os.path.join(tmp, "raw.png"), os.path.join(tmp, "screen.jpg")
        p = subprocess.run(["screencapture", "-x", "-m", "-C", "-t", "png", raw],
                           capture_output=True, text=True, timeout=20)
        if p.returncode != 0 or not os.path.exists(raw):
            raise ScreenError("The screenshot failed: " + ((p.stderr or "").strip() or "no file") + PERMISSION_HELP)
        long_side = min(LONG_SIDE, int(max(dw, dh)))
        subprocess.run(["sips", "-Z", str(long_side), "-s", "format", "jpeg", "-s", "formatOptions", "70",
                        raw, "--out", small], capture_output=True, text=True, timeout=30, check=True)
        w, h = _sips_size(small)
        jpeg = Path(small).read_bytes()  # temp files are deleted when this block ends: kept in memory only
    info = {"width": w, "height": h, "sx": dw / w, "sy": dh / h, "taken": time.time()}
    with _lock:
        _state.turn.shot = info
    return jpeg, info


def _describe_shot(info: dict, front: dict) -> str:
    app = front.get("name") or "unknown"
    win = f', window "{front["window"]}"' if front.get("window") else ""
    t = _state.turn
    return (f"Screenshot of the main display, {info['width']}x{info['height']} pixels; give screen_actions "
            f"coordinates in this image's pixels. Frontmost app: {app}{win}. Screen control budget left this "
            f"request: {MAX_SEQUENCES - t.sequences} batches, {MAX_ACTIONS - t.actions} actions.")


# ------------------------------------------------------------------ tools
@tool("Take a screenshot of the Mac's main display and look at it. ONLY use this when the user asks you, in "
      "their current request, to look at their screen or to do something on screen (e.g. 'what's on my "
      "screen', 'read this error', 'fill out this form'). Never on your own initiative. It's also how you "
      "start a screen_actions task: look first, then act.",
      {"request": {"type": "string", "description": "The user's words asking you to look or act, quoted"}})
def see_screen(request: str) -> object:
    if not enabled():
        return OFF_MESSAGE
    if not request.strip():
        return "Only look at the screen when the user asks you to; quote their request."
    if not _rate_ok():
        return f"That's already {SHOTS_PER_MINUTE} screenshots in the last minute; wait a moment."
    status = helper.call("status")
    jpeg, info = capture(status)
    front = status.get("frontmost") or {}
    try:
        _bus().tool("screen", {"app": front.get("name", ""), "size": f"{info['width']}x{info['height']}"})
    except Exception:
        pass
    audit("see", app=front.get("name", ""), size=[info["width"], info["height"]])
    return Image(jpeg, "image/jpeg", _describe_shot(info, front))


ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "do": {"type": "string", "enum": ["click", "double_click", "right_click", "move", "scroll", "type",
                                          "key", "wait"]},
        "target": {"type": "string", "description": "What this step is aimed at, in words the user will "
                   "see, e.g. 'First name field', 'Next button', 'job description area'"},
        "x": {"type": "integer", "description": "Screenshot pixel x (click, move, scroll)"},
        "y": {"type": "integer", "description": "Screenshot pixel y (click, move, scroll)"},
        "text": {"type": "string", "description": "For type: the text, one line, no Return"},
        "keys": {"type": "string", "description": "For key: e.g. tab, return, escape, cmd+a, shift+tab"},
        "amount": {"type": "integer", "description": "For scroll: notches, positive scrolls down, negative up"},
        "seconds": {"type": "number", "description": "For wait: 0.1 to 5"},
    },
    "required": ["do", "target"],
    "additionalProperties": False,
}


@dataclass
class Step:
    do: str
    target: str
    x: Optional[int] = None
    y: Optional[int] = None
    text: str = ""
    keys: str = ""
    amount: int = 0
    seconds: float = 0.0
    keycode: int = 0
    flags: int = 0
    combo: frozenset = frozenset()
    key: str = ""

    def point(self, shot: dict) -> Tuple[float, float]:
        return round(self.x * shot["sx"], 1), round(self.y * shot["sy"], 1)

    def summary(self) -> str:
        where = f" at ({self.x}, {self.y})" if self.x is not None else ""
        if self.do == "type":
            shown = self.text if len(self.text) <= 60 else self.text[:57] + "..."
            return f'type "{shown}" into {self.target}'
        if self.do == "key":
            return f"press {self.keys} ({self.target})"
        if self.do == "scroll":
            return f"scroll {'down' if self.amount > 0 else 'up'} {abs(self.amount)} on {self.target}{where}"
        if self.do == "wait":
            return f"wait {self.seconds:g}s ({self.target})"
        return f"{self.do.replace('_', ' ')} {self.target}{where}"


POINTER = {"click", "double_click", "right_click", "move", "scroll"}


def validate(actions: List[dict], shot: Optional[dict]) -> List[Step]:
    """Check a batch before asking the user. Raises ScreenError with what's wrong."""
    if not isinstance(actions, list) or not actions:
        raise ScreenError("No actions given.")
    if len(actions) > MAX_PER_SEQUENCE:
        raise ScreenError(f"That's {len(actions)} actions; one batch can have at most {MAX_PER_SEQUENCE}. Split it.")
    steps = []
    for i, a in enumerate(actions, 1):
        if not isinstance(a, dict):
            raise ScreenError(f"Action {i} isn't an object.")
        do, target = str(a.get("do", "")), str(a.get("target", "")).strip()
        if do not in ACTION_SCHEMA["properties"]["do"]["enum"]:
            raise ScreenError(f"Action {i}: unknown action {do!r}.")
        if not target or len(target) > 200:
            raise ScreenError(f"Action {i}: say in a few words what it's aimed at (target).")
        s = Step(do=do, target=target)
        if shot is None:
            raise ScreenError("Look at the screen with see_screen first, so every step is based on what's there.")
        if do in POINTER:
            try:
                s.x, s.y = int(a["x"]), int(a["y"])
            except (KeyError, TypeError, ValueError):
                raise ScreenError(f"Action {i} ({do}) needs x and y from the screenshot.")
            if not (0 <= s.x < shot["width"] and 0 <= s.y < shot["height"]):
                raise ScreenError(f"Action {i}: ({s.x}, {s.y}) is outside the {shot['width']}x{shot['height']} "
                                  "screenshot.")
        if do == "scroll":
            s.amount = int(a.get("amount") or 0)
            if not s.amount or abs(s.amount) > 25:
                raise ScreenError(f"Action {i}: scroll amount must be between -25 and 25, and not 0.")
        elif do == "type":
            s.text = str(a.get("text", ""))
            if not s.text:
                raise ScreenError(f"Action {i}: nothing to type.")
            if len(s.text) > MAX_TYPE_CHARS:
                raise ScreenError(f"Action {i}: at most {MAX_TYPE_CHARS} characters per type step.")
            if any(ord(c) < 32 or ord(c) == 127 for c in s.text):
                raise ScreenError(f"Action {i}: type steps can't contain Return, Tab or other control "
                                  "characters; use a key step for those.")
            why = text_refusal(s.text)
            if why or SENSITIVE_FIELD.search(target):
                raise ScreenError(f"Action {i}: " + (why or f"\"{target}\" sounds like a password or payment "
                                  "field. I never type passwords or payment details; ask the user to type it."))
        elif do == "key":
            s.keys = str(a.get("keys", ""))
            s.keycode, s.flags, s.combo, s.key = parse_keys(s.keys)
        elif do == "wait":
            s.seconds = float(a.get("seconds") or 1)
            if not 0.1 <= s.seconds <= 5:
                raise ScreenError(f"Action {i}: wait between 0.1 and 5 seconds.")
        steps.append(s)
    return steps


def approval_text(app: str, goal: str, steps: List[Step]) -> str:
    lines = [f"Control the screen in {app}?", f"  Goal: {goal}"]
    lines += [f"  {i}. {s.summary()}" for i, s in enumerate(steps, 1)]
    lines.append("  (Submit, send, buy, apply or delete clicks and the Return key get their own question. "
                 "Move the mouse to stop.)")
    return "\n".join(lines)


class Halt(Exception):
    """Stop this batch, and the rest of the request."""


def _check_live(app: str, expect: Optional[Tuple[float, float]], stop: Callable[[], bool]) -> dict:
    """Before each step: Stop pressed? Mouse grabbed? Still the right app in front? Returns the status."""
    if stop():
        raise Halt("The user pressed Stop on the dashboard.")
    st = helper.call("status")
    front = st.get("frontmost") or {}
    if expect is not None:
        c = st.get("cursor") or {}
        if math.hypot(float(c.get("x", 0)) - expect[0], float(c.get("y", 0)) - expect[1]) > MOVED_TOLERANCE:
            raise Halt("The user moved the mouse, which means stop.")
    if not same_app(app, front):
        raise Halt(f"{front.get('name') or 'Another app'} came to the front instead of {app}; I stopped rather "
                   "than act on the wrong window.")
    if HUD_TITLE in (front.get("window") or "").lower():
        raise Halt("The Jarvis dashboard is in front; screen control never touches it.")
    return st


def refocus(home: dict) -> Tuple[float, float]:
    """After the user answers an approval (typing y in Terminal or clicking the HUD moves the focus and the
    mouse), bring the approved app and window back to the front. Only ever the app that was approved.
    Returns where the mouse is now, which is where it's expected to stay."""
    st = helper.call("status")
    front = st.get("frontmost") or {}
    if home.get("pid") and (front.get("pid") != home["pid"] or
                            (home.get("window") and front.get("window") != home["window"])):
        args = [home["pid"]] + ([home["window"]] if home.get("window") else [])
        helper.call("activate", *args)
        st = helper.call("status")
    c = st.get("cursor") or {}
    return float(c.get("x", 0)), float(c.get("y", 0))


def run_steps(app: str, steps: List[Step], shot: dict, ask: Callable[..., bool] = None,
              stop: Callable[[], bool] = lambda: False, pause: float = STEP_PAUSE,
              home: Optional[dict] = None) -> Tuple[int, str]:
    """Do an approved batch. Returns (steps done, why it stopped early or "")."""
    ask = ask or confirm
    home = home or {}
    done = 0
    try:
        expect = refocus(home)
        for i, s in enumerate(steps, 1):
            st = _check_live(app, expect, stop)
            front_pid = (st.get("frontmost") or {}).get("pid")
            overlay.show(f"JARVIS is controlling the screen · step {i} of {len(steps)}: {s.summary()[:80]} · "
                         "move the mouse to stop")
            if s.do in POINTER:
                x, y = s.point(shot)
                if s.do != "move" and s.do != "scroll":
                    chain = helper.call("element", x, y).get("chain") or []
                    if chain and chain[0].get("pid") == overlay.pid():
                        chain = []  # the point is on our own red border or banner; judge by the target words
                    pid = chain[0].get("pid") if chain else None
                    if pid and front_pid and pid != front_pid:
                        raise Halt(f"The spot for \"{s.target}\" belongs to another app or system UI (the Dock, "
                                   f"the menu bar or a notification), not {app}.")
                    hit = risky_click(chain, s.target)
                    if hit and s.do != "right_click":
                        if not ask(f"Allow this exact step in {app}?\n  {s.summary()}\n  It looks like it would "
                                   f"submit, send, buy, apply or delete: \"{hit}\"",
                                   spoken=f"This click would press {hit[:40]}. Should I click it?"):
                            audit("declined", app=app, do=s.do, target=s.target, hit=hit)
                            raise Halt(f"The user said no to clicking \"{hit}\". Leave it for them.")
                        audit("confirmed", app=app, do=s.do, target=s.target, hit=hit)
                        expect = refocus(home)
                        _check_live(app, expect, stop)
                if s.do == "move":
                    helper.call("move", x, y)
                elif s.do == "scroll":
                    helper.call("scroll", x, y, s.amount * SCROLL_PX)
                else:
                    helper.call("click", x, y, "right" if s.do == "right_click" else "left",
                                2 if s.do == "double_click" else 1)
                expect = (x, y)
            elif s.do == "type":
                focused = helper.call("focused").get("chain") or []
                why = field_refusal(focused, s.target)
                if why:
                    audit("refused", app=app, do="type", target=s.target, reason=why[:120])
                    raise Halt(why)
                helper.call("type", stdin=s.text)
            elif s.do == "key":
                focused = helper.call("focused").get("chain") or []
                risk = key_may_submit(s.key, s.combo, focused)
                if risk:
                    if not ask(f"Allow this exact step in {app}?\n  {s.summary()}\n  ({risk})",
                               spoken=f"Pressing {s.keys} might submit this. Should I?"):
                        audit("declined", app=app, do="key", keys=s.keys)
                        raise Halt(f"The user said no to pressing {s.keys}. Leave it for them.")
                    audit("confirmed", app=app, do="key", keys=s.keys)
                    expect = refocus(home)
                    _check_live(app, expect, stop)
                helper.call("key", s.keycode, s.flags)
            elif s.do == "wait":
                time.sleep(s.seconds)
            audit("did", app=app, do=s.do, target=s.target,
                  **({"at": list(s.point(shot))} if s.x is not None else {}),
                  **({"chars": len(s.text)} if s.do == "type" else {}),
                  **({"keys": s.keys} if s.do == "key" else {}))
            done += 1
            with _lock:
                _state.turn.actions += 1
            time.sleep(pause)
    except Halt as h:
        with _lock:
            _state.turn.halted = str(h)
        audit("halted", app=app, reason=str(h)[:200], done=done)
        return done, str(h)
    except (ScreenError, subprocess.SubprocessError, OSError) as e:
        audit("failed", app=app, reason=str(e)[:200], done=done)
        return done, f"An action failed: {e}"
    return done, ""


@tool("Do things on the Mac's screen: click, double-click, right-click, move the mouse, scroll, type text and "
      "press keys, in the app that's in front. Only for something the user asked for in this request. First "
      "look with see_screen; coordinates are pixels in the latest screenshot. Send a short batch of steps "
      "(e.g. click a field, type, press tab, type, ...); ordinary steps run right away (a recent screenshot carries over between requests), then you get a fresh "
      "screenshot back to check the result and plan the next batch. Never type passwords, card numbers or "
      "other payment details: leave those fields for the user. Clicks that submit, send, buy, apply, post or "
      "delete, and the Return key, are asked about separately; say what will be submitted. Use open_app to "
      "switch apps; terminals, password managers and System Settings are off limits. If the user moves the "
      "mouse or says no, stop and tell them where things stand.",
      {"app": {"type": "string", "description": "The app that must be in front, e.g. 'Safari', 'Google Chrome'"},
       "goal": {"type": "string", "description": "One short sentence the user will see: what this batch does"},
       "actions": {"type": "array", "minItems": 1, "maxItems": MAX_PER_SEQUENCE, "items": ACTION_SCHEMA}})
def screen_actions(app: str, goal: str, actions: list) -> object:
    if not enabled():
        return OFF_MESSAGE
    t = _state.turn
    if t.halted:
        return f"Screen control is stopped for this request: {t.halted} Tell the user where things stand."
    if t.sequences >= MAX_SEQUENCES or t.actions >= MAX_ACTIONS:
        return (f"That's the limit for one request ({MAX_SEQUENCES} batches or {MAX_ACTIONS} actions). Stop, tell "
                "the user what's done and what's left; they can ask you to carry on.")
    try:
        if (_bus().approval or None) is not None:
            return "Another approval is waiting; screen control won't act until it's answered."
    except Exception:
        pass
    try:
        steps = validate(actions, t.shot)
        if t.actions + len(steps) > MAX_ACTIONS:
            raise ScreenError(f"Only {MAX_ACTIONS - t.actions} actions are left for this request; send fewer.")
        st = helper.call("status")
        front = st.get("frontmost") or {}
        why = denied_reason(app) or denied_reason(front.get("name", ""), front.get("bundle", ""))
        if why:
            raise ScreenError(why)
        if not same_app(app, front):
            raise ScreenError(f"{front.get('name') or 'Another app'} is in front, not {app}. Bring {app} to the "
                              "front with open_app, look again, then act.")
        if HUD_TITLE in (front.get("window") or "").lower():
            raise ScreenError("The Jarvis dashboard is in front; screen control never touches it.")
        if not st.get("accessibility"):
            raise ScreenError("macOS hasn't given Jarvis Accessibility permission, so clicks and keys would be "
                              "ignored." + PERMISSION_HELP)
        if t.shot and time.time() - t.shot["taken"] > 120:
            raise ScreenError("The last screenshot is over two minutes old. Look again with see_screen first.")
    except ScreenError as e:
        audit("refused", app=app, goal=goal[:120], reason=str(e)[:200])
        return f"Refused: {e}"

    with _lock:
        t.sequences += 1
    question = approval_text(app, goal, steps)
    spoken = f"May I use the screen in {app}? {goal.strip().rstrip('.')}, {len(steps)} step{'s' * (len(steps) > 1)}."
    if not auto_approve() and not confirm(question, spoken=spoken):
        audit("declined", app=app, goal=goal[:120], steps=len(steps))
        return "The user declined these screen actions. Don't retry them unless they ask."
    audit("approved", app=app, goal=goal[:120], steps=len(steps))
    try:
        _bus().clear_screen_stop()
    except Exception:
        pass

    shot = t.shot
    try:
        stop = _bus().screen_stop_requested
    except Exception:
        stop = lambda: False  # noqa: E731
    home = {"pid": front.get("pid"), "window": front.get("window", "")}
    done, why = run_steps(app, steps, shot, stop=stop, home=home)
    report = f"Did {done} of {len(steps)} steps." + (f" Stopped: {why}" if why else "")
    if _state.turn.halted:
        overlay.stop()
        return report + " Don't continue; tell the user what's done and what's left."
    time.sleep(0.6)  # let the page react before looking
    try:
        status = helper.call("status")
        jpeg, info = capture(status)
    except ScreenError as e:
        return report + f" (Couldn't take a new screenshot: {e})"
    return Image(jpeg, "image/jpeg", report + " The screen now: " + _describe_shot(info, status.get("frontmost") or {}))


@tool("Turn screen control (see_screen and screen_actions) on or off, or check its status and permissions. "
      "Only change it when the user asks. Turning it on asks the user to approve.",
      {"action": {"type": "string", "enum": ["on", "off", "status"]}})
def screen_control(action: str) -> str:
    if action == "off":
        set_enabled(False)
        return "Screen control is off."
    if action == "on":
        if enabled():
            return "Screen control is already on."
        if not confirm("Turn on screen control?\n  Jarvis will be able to look at your screen and, with your "
                       "approval for each batch, click and type.\n  It stays on until you turn it off or restart.",
                       spoken="Turn on screen control?"):
            return "The user decided not to turn on screen control."
        set_enabled(True)
    try:
        st = helper.call("status")
    except Exception as e:
        return f"Screen control is {'on' if enabled() else 'off'}, but the helper didn't start: {e}"
    missing = [n for n, k in (("Accessibility", "accessibility"), ("Screen Recording", "screen_recording"))
               if not st.get(k)]
    perms = ("macOS permissions are all set." if not missing else
             f"macOS hasn't granted {' or '.join(missing)} yet." + PERMISSION_HELP)
    return (f"Screen control is {'on' if enabled() else 'off'}. {perms} Limits per request: {MAX_SEQUENCES} "
            f"approved batches, {MAX_ACTIONS} actions.")


# ------------------------------------------------------------------ --screen-test
def screen_test(interactive: bool = True) -> str:
    """For `python -m jarvis --screen-test`: build the helper, check and request permissions, take a test
    screenshot, read the element under the mouse, show the overlay, and (if you say so) wiggle the mouse."""
    from .memory import DATA
    out = []
    print("Building and starting the screen helper…", flush=True)
    st = helper.call("status")
    if not (st.get("accessibility") and st.get("screen_recording")):
        print("Asking macOS for permission (a dialog may appear)…", flush=True)
        st = helper.call("request")
    acc, rec = bool(st.get("accessibility")), bool(st.get("screen_recording"))
    d = st.get("display") or {}
    out.append(f"Accessibility (clicks and keys): {'granted' if acc else 'NOT granted'}")
    out.append(f"Screen Recording (screenshots):  {'granted' if rec else 'NOT granted'}")
    out.append(f"Main display: {d.get('width', 0):.0f}x{d.get('height', 0):.0f} points at {d.get('scale', 1):g}x, "
               f"{d.get('count', 0)} display(s). Frontmost app: {(st.get('frontmost') or {}).get('name', '?')}")
    if rec:
        jpeg, info = capture(st)
        path = Path(DATA) / "screen-test.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg)
        out.append(f"Screenshot: {info['width']}x{info['height']} px, {len(jpeg) // 1024} KB -> {path}  "
                   f"(open {path})")
    if acc:
        c = st.get("cursor") or {}
        chain = helper.call("element", c.get("x", 0), c.get("y", 0)).get("chain") or []
        if chain:
            el = chain[0]
            out.append(f"Under the mouse: {el.get('role_description') or el.get('role')} "
                       f"\"{_words(el)[:60]}\"")
        else:
            out.append("Under the mouse: nothing readable (try hovering over a button and run it again).")
    print("\n".join(out), flush=True)
    out = []
    print("Showing the red 'in control' border for 3 seconds…", flush=True)
    overlay.show("JARVIS screen control test · this border shows whenever Jarvis is in control")
    time.sleep(3)
    overlay.stop()
    if acc and interactive:
        try:
            answer = input("Move the mouse in a small square to test control? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer in ("y", "yes"):
            c = helper.call("status").get("cursor") or {}
            x, y = float(c.get("x", 0)), float(c.get("y", 0))
            for dx, dy in ((40, 0), (40, 40), (0, 40), (0, 0)):
                helper.call("move", x + dx, y + dy)
                time.sleep(0.25)
            out.append("Moved the mouse in a square and back. Control works.")
    if not (acc and rec):
        out.append("\nTo finish setup:" + PERMISSION_HELP.replace(" To fix it:", ""))
        out.append("If you start Jarvis some other way than Terminal (iTerm, VS Code), turn on that app instead.")
    else:
        out.append("\nAll set." + ("" if enabled() else
                                  " Screen control is still off for Jarvis: add JARVIS_SCREEN_CONTROL=on to .env, "
                                  "start with --screen-control, or say \"turn on screen control\"."))
    return "\n".join(out)
