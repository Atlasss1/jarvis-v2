"""Play a HUD presentation on its own, without the rest of Jarvis (handy for filming).

    .venv/bin/python -m jarvis.hud.present exo_explainer             # opens the HUD, counts down, presents with voice
    .venv/bin/python -m jarvis.hud.present exo_explainer --no-voice  # visuals only, timed (for your own voiceover)
    .venv/bin/python -m jarvis.hud.present exo_explainer --audio vo.mp3  # play a recorded voiceover; beats follow their "at" cues
    .venv/bin/python -m jarvis.hud.present --list

It starts its own HUD server (port 8765, or a free one if Jarvis is already running), opens it in
your browser, waits for the page to connect, counts down, then plays the sheet: each visual comes
up, then Jarvis says its line. Put the browser in full screen (F) before the countdown ends.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

from . import server, visuals
from .bus import bus


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m jarvis.hud.present", description=__doc__.split("\n\n")[0])
    ap.add_argument("sheet", nargs="?", help="sheet name, e.g. exo_explainer")
    ap.add_argument("--list", action="store_true", help="list the sheets and exit")
    ap.add_argument("--no-voice", action="store_true", help="don't speak; time each beat by its word count")
    ap.add_argument("--audio", help="play this recorded voiceover (any file afplay can play) instead of speaking; "
                                    "give beats \"at\" cues in seconds to line them up")
    ap.add_argument("--voice", default="Daniel", help="macOS voice for `say` (Jarvis uses Daniel)")
    ap.add_argument("--rate", type=int, default=185, help="speaking rate (words per minute)")
    ap.add_argument("--countdown", type=int, default=5, help="seconds to wait after the page connects")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open the browser (open the printed URL yourself)")
    a = ap.parse_args(argv)

    if a.list or not a.sheet:
        print("Sheets:", ", ".join(visuals.list_sheets()) or "none")
        return 0
    sheet = visuals.load_sheet(a.sheet)  # validates every visual before anything opens
    if a.audio:
        from pathlib import Path
        if not Path(a.audio).expanduser().is_file():
            print(f"No such audio file: {a.audio}")
            return 1
        a.no_voice = True
        if not any("at" in b for b in sheet["beats"]):
            print("Note: no beat has an \"at\" cue, so the visuals are timed by word count, not by your audio.")

    try:
        url = server.start(a.port)
    except OSError:  # Jarvis is already running on 8765: use a free port
        url = server.start(0)
    url += "?present"
    print(f"HUD: {url}")
    bus.set_state("idle")
    if not a.no_open:
        subprocess.run(["open", url], check=False)

    print("Waiting for the HUD page to connect…", flush=True)
    t0 = time.time()
    while not bus.has_viewers():
        if time.time() - t0 > 120:
            print("No HUD page connected in 2 minutes. Open the URL above and try again.")
            return 1
        time.sleep(0.2)
    for n in range(a.countdown, 0, -1):
        print(f"  starting in {n}…", flush=True)
        time.sleep(1)

    speaker = None
    if not a.no_voice:
        from ..voice import Mouth
        speaker = Mouth(voice=a.voice, rate=a.rate).say
    print(f"Presenting: {sheet.get('title', a.sheet)} ({len(sheet['beats'])} beats)")
    player = None
    try:
        if a.audio:
            from pathlib import Path
            player = subprocess.Popen(["afplay", str(Path(a.audio).expanduser())])
        print(visuals.present(a.sheet, speak=not a.no_voice, speaker=speaker))
    except KeyboardInterrupt:
        visuals.hide()
        print("Stopped.")
    finally:
        if player and player.poll() is None:
            player.terminate()
    time.sleep(0.6)  # let the last fold-away reach the page
    return 0


if __name__ == "__main__":
    sys.exit(main())
