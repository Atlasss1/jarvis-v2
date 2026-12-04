"""Tiny tool registry: each tool is a Python function plus a JSON schema for Claude."""
from __future__ import annotations

import json
import subprocess
from typing import Any, Callable, Dict, List, Optional

_TOOLS: Dict[str, dict] = {}

# Set by main.py so tools can ask the user before doing anything risky.
_confirm: Callable[..., bool] = lambda question, spoken="": False


def set_confirm(fn: Callable[..., bool]) -> None:
    global _confirm
    _confirm = fn


def confirm(question: str, spoken: str = "") -> bool:
    """Ask the user. `question` is shown on screen; `spoken` is a short version Jarvis says out loud."""
    return _confirm(question, spoken)


# Where the request being handled right now came from: None (voice, keyboard, HUD at the Mac) or
# "discord". main.py sets it around each Discord turn. Approvals for remote requests are asked
# remotely, and nothing is auto-approved for them (see tools/screen.py auto_approve).
_remote: Optional[str] = None


def set_remote_turn(origin: Optional[str]) -> None:
    global _remote
    _remote = origin


def remote_turn() -> Optional[str]:
    return _remote


def tool(description: str, params: Optional[Dict[str, dict]] = None, required: Optional[List[str]] = None):
    """Register a function as a Claude tool."""
    params = params or {}

    def deco(fn: Callable[..., Any]):
        _TOOLS[fn.__name__] = {
            "fn": fn,
            "schema": {
                "name": fn.__name__,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": params,
                    "required": required if required is not None else list(params),
                    "additionalProperties": False,
                },
            },
        }
        return fn

    return deco


def schemas() -> List[dict]:
    return [t["schema"] for t in _TOOLS.values()]


class Image:
    """Return this from a tool to show Claude a picture, with optional text alongside it."""

    def __init__(self, data: bytes, mime: str = "image/jpeg", text: str = ""):
        self.data, self.mime, self.text = data, mime, text


def _call(name: str, args: dict):
    if name not in _TOOLS:
        raise ValueError(f"Unknown tool: {name}")
    return _TOOLS[name]["fn"](**args)


def _text(result) -> str:
    if isinstance(result, Image):
        return result.text or f"(image, {len(result.data)} bytes)"
    return result if isinstance(result, str) else json.dumps(result, default=str)


def run(name: str, args: dict) -> str:
    return _text(_call(name, args))


def run_content(name: str, args: dict) -> List[dict]:
    """Like run(), but as MCP content blocks, so tools that return an Image reach Claude as a picture."""
    result = _call(name, args)
    if isinstance(result, Image):
        import base64
        blocks = [{"type": "image", "data": base64.b64encode(result.data).decode(), "mimeType": result.mime}]
        return ([{"type": "text", "text": result.text}] if result.text else []) + blocks
    return [{"type": "text", "text": _text(result)}]


def sh(cmd: List[str], timeout: int = 30) -> str:
    """Run a command and return stdout, raising on failure."""
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip() or f"exit code {p.returncode}")
    return p.stdout.strip()


def osascript(script: str, timeout: int = 60) -> str:
    return sh(["osascript", "-e", script], timeout=timeout)


def as_str(s: str) -> str:
    """Quote a Python string as an AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
