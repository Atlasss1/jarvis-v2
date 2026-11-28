"""Control the Mac: apps, volume, battery, shell and AppleScript (risky ones ask first)."""
from .registry import as_str, confirm, osascript, sh, tool


@tool("Open (launch or bring to front) a macOS application by name, e.g. 'Safari', 'Spotify', 'Notes'.",
      {"name": {"type": "string", "description": "Application name"}})
def open_app(name: str) -> str:
    sh(["open", "-a", name])
    return f"Opened {name}."


@tool("Quit a running macOS application by name.",
      {"name": {"type": "string", "description": "Application name"}})
def quit_app(name: str) -> str:
    osascript(f"tell application {as_str(name)} to quit")
    return f"Quit {name}."


@tool("Open a URL in the default browser.", {"url": {"type": "string"}})
def open_url(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    sh(["open", url])
    return f"Opened {url}."


@tool("Set the system output volume (0-100), or mute/unmute.",
      {"level": {"type": "integer", "description": "0-100; use -1 to toggle mute"}})
def set_volume(level: int) -> str:
    if level < 0:
        muted = osascript("output muted of (get volume settings)") == "true"
        osascript(f"set volume output muted {'false' if muted else 'true'}")
        return "Unmuted." if muted else "Muted."
    level = max(0, min(100, level))
    osascript(f"set volume output volume {level} without output muted")
    return f"Volume set to {level}."


@tool("Get battery level, charging state, and the list of running apps.")
def system_status() -> str:
    batt = sh(["pmset", "-g", "batt"]).splitlines()
    try:
        apps = osascript('tell application "System Events" to get name of every process whose background only is false',
                         timeout=15)
    except Exception:
        apps = "unavailable (grant Automation access to System Events in System Settings › Privacy & Security)"
    return f"Battery: {batt[-1].strip() if batt else 'unknown'}\nRunning apps: {apps}"


def _ask(what: str, reason: str) -> str:
    """What Jarvis says out loud when asking: 'May I run a command? Merge the webcam branch.'"""
    reason = reason.strip().rstrip(".")
    return f"May I {what}? {reason[:1].upper() + reason[1:]}." if reason else f"May I {what}?"


@tool("Run a shell command (zsh) on the user's Mac. The user is asked to approve it first. "
      "Prefer the dedicated tools when one fits.",
      {"command": {"type": "string"}, "reason": {"type": "string", "description": "One short sentence: why"}})
def run_shell(command: str, reason: str) -> str:
    if not confirm(f"Run shell command?\n  $ {command}\n  ({reason})", spoken=_ask("run a command", reason)):
        return "The user declined to run this command."
    out = sh(["/bin/zsh", "-lc", command], timeout=120)
    return out[-4000:] or "(no output)"


@tool("Run an AppleScript to automate a Mac app (Music, Finder, Messages, etc.). "
      "The user is asked to approve it first.",
      {"script": {"type": "string"}, "reason": {"type": "string", "description": "One short sentence: why"}})
def run_applescript(script: str, reason: str) -> str:
    if not confirm(f"Run AppleScript?\n{script}\n  ({reason})", spoken=_ask("run an AppleScript", reason)):
        return "The user declined to run this script."
    return osascript(script, timeout=120) or "(done)"
