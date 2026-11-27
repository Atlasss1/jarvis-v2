"""Start Jarvis when you log in: a LaunchAgent that opens Jarvis (with the dashboard) in a Terminal window.

Running inside Terminal means Jarvis keeps Terminal's microphone and automation permissions, and you can
see it and type to it. Remove it with `python -m jarvis --uninstall-login`.
"""
import os
import plistlib
import shlex
import subprocess
from pathlib import Path

LABEL = "com.jarvis.assistant"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
ROOT = Path(__file__).resolve().parents[1]


def install() -> str:
    cmd = f"cd {shlex.quote(str(ROOT))} && .venv/bin/python -m jarvis --hud"
    script = f'tell application "Terminal" to do script "{cmd}"'
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with PLIST.open("wb") as f:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": ["/usr/bin/osascript", "-e", script],
            "RunAtLoad": True,
            "StandardErrorPath": str(ROOT / "data" / "login.log"),
        }, f)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(PLIST)], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0 and "already" not in r.stderr.lower():
        return f"Saved {PLIST}, but launchctl said: {r.stderr.strip()}"
    return (f"Jarvis will start in a Terminal window each time you log in ({PLIST}).\n"
            "Remove it with: .venv/bin/python -m jarvis --uninstall-login")


def uninstall() -> str:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(PLIST)], capture_output=True)
    if PLIST.exists():
        PLIST.unlink()
        return "Jarvis won't start at login anymore."
    return "Jarvis wasn't set to start at login."
