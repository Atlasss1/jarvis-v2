"""Live EMG on the Jarvis HUD: your bicep as a scrolling graph on the stage (Night Shift Labs, Mark I Ep. 2).

    .venv/bin/python -m jarvis.hud.emg_live --sim           # no hardware: SPACE / 1-9 flex, X pad off, U unplug
    .venv/bin/python -m jarvis.hud.emg_live                 # listen for the ESP32 (UDP 41234)
    .venv/bin/python -m jarvis.hud.emg_live --voice         # Jarvis says the live lines ("Signal acquired, sir.")

The ESP32 (~/jarvis-nightshift/projects/exoskeleton/emg/firmware/emg_stream) filters the generic EMG module and
sends "seq,millis,v1..v10" packets 50 times a second. This module feeds them through emg_core (the same rules the
motor gets in Ep. 3: 10 % dead band, proportional to 18 Nm, ZERO on any fault) and streams a reading to the HUD
25 times a second as {"type": "emg", ...}. The page draws it in an "emg" visual (static/visuals.js).
Keys on the HUD page while the panel is up: R rest, M max, T target 25/50/75/off.

SAFETY: while the pads are on your skin the ESP32 runs on a USB power bank and talks over Wi-Fi only.
"""
from __future__ import annotations

import argparse
import random
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from . import visuals
from .bus import bus
from .emg_core import ADC_MAX, EmgProcessor

UDP_PORT = 41234
RATE = 500.0
LB_PER_NM = 1 / 0.33 / 4.448   # Nm at the elbow -> lb at the hand (0.33 m forearm lever)
TARGETS = [None, 25, 50, 75]


class EmgLive:
    def __init__(self, sim: bool = False, voice: bool = False, say: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.p = EmgProcessor()
        self.sim, self.voice, self.clock = sim, voice, clock
        self._say = say
        self.lock = threading.Lock()
        self.target = None
        self.sim_flex = self.sim_level = 0.0
        self.sim_fault = ""
        self.packets = 0
        self._last_state = "NO DATA"
        self._said_acquired = False
        self._last_say = -10.0
        self._was_cal = None
        self.running = False

    # ---------------------------------------------------------------- input
    def feed(self, samples) -> None:
        with self.lock:
            self.p.feed(samples, self.clock(), RATE)
            self.packets += 1

    @staticmethod
    def parse(data: bytes):
        """'seq,millis,v1,...,v10' -> [v1..v10] (None if it isn't one of our packets)."""
        try:
            parts = data.decode().strip().split(",")
            vals = [float(x) for x in parts[2:12]]
        except (UnicodeDecodeError, ValueError):
            return None
        return vals if len(parts) >= 3 and all(0 <= v <= 65535 for v in vals) else None

    def command(self, c: str, arg: str = "") -> bool:
        """From the HUD page (POST /api/emg) or Jarvis: rest, max, target, sim_flex <0..1>, sim_fault pull|unplug."""
        with self.lock:
            if c in ("rest", "max"):
                self.p.start_calibration(c, self.clock())
            elif c == "target":
                self.target = TARGETS[(TARGETS.index(self.target) + 1) % len(TARGETS)]
                if self.target:
                    self.say(f"Target: {self.target} percent.")
            elif c == "sim_flex" and self.sim:
                self.sim_flex = max(0.0, min(1.0, float(arg or 0)))
            elif c == "sim_fault" and self.sim and arg in ("pull", "unplug"):
                self.sim_fault = "" if self.sim_fault == arg else arg
            else:
                return False
        return True

    # --------------------------------------------------------------- output
    def snapshot(self) -> dict:
        with self.lock:
            now = self.clock()
            cal_now = self.p.calibrating
            r = self.p.reading(now)
            cal = self.p.cal
            snap = {"type": "emg", "v": round(r.value, 1), "pct": round(r.pct, 1), "assist": round(r.assist, 2),
                    "lb": round(r.assist * LB_PER_NM, 1), "state": r.state, "detail": r.detail,
                    "rest": cal.rest, "max": cal.max, "ready": cal.ready, "calibrating": cal_now,
                    "cal_left": max(0.0, round(self.p._rec_until - now, 1)) if cal_now else 0,
                    "target": self.target, "sim": self.sim, "sim_fault": self.sim_fault, "packets": self.packets}
        if self._was_cal and not cal_now:
            self.say("Zero set." if self._was_cal == "rest" else "One hundred set.")
        self._was_cal = cal_now
        self._voice_events(r.state)
        return snap

    def _voice_events(self, state: str) -> None:
        if state == self._last_state:
            return
        if state in ("OK", "UNCALIBRATED") and self._last_state == "NO DATA" and not self._said_acquired:
            self.say("Signal acquired, sir.")
            self._said_acquired = True
        elif state == "SIGNAL LOST":
            self.say("Signal lost. Assist zero.")
        elif state == "NO DATA" and self._said_acquired:
            self.say("No data. Assist zero.")
        self._last_state = state

    def say(self, text: str) -> None:
        if not self.voice or self.clock() - self._last_say < 1.2:
            return
        self._last_say = self.clock()
        if self._say:
            self._say(text)
            return
        try:
            subprocess.Popen(["say", "-v", "Daniel", "-r", "185", text])
        except OSError:
            pass

    # ------------------------------------------------------------- simulator
    def sim_packet(self, rng: random.Random):
        """One 50 Hz packet of a fake bicep *after* the ESP32's filtering: rest ~150, max ~2600, a little hum."""
        self.sim_level += (self.sim_flex - self.sim_level) * 0.12
        if self.sim_fault == "unplug":
            return None
        if self.sim_fault == "pull":
            return [ADC_MAX] * 10
        base = 150 + self.sim_level * 2450
        return [max(0, min(ADC_MAX, base + rng.gauss(0, 10 + 90 * self.sim_level))) for _ in range(10)]

    # ----------------------------------------------------------------- loops
    def _udp_loop(self, port: int) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
        sock.settimeout(0.5)
        while self.running:
            try:
                data, _ = sock.recvfrom(2048)
            except socket.timeout:
                continue
            vals = self.parse(data)
            if vals:
                self.feed(vals)
        sock.close()

    def _sim_loop(self) -> None:
        rng = random.Random()
        while self.running:
            pkt = self.sim_packet(rng)
            if pkt:
                self.feed(pkt)
            time.sleep(10 / RATE)

    def _publish_loop(self) -> None:
        while self.running:
            bus.stream(self.snapshot())
            time.sleep(1 / 25)

    def start(self, port: int = UDP_PORT) -> None:
        global ACTIVE
        self.running = True
        src = threading.Thread(target=self._sim_loop if self.sim else self._udp_loop,
                               args=() if self.sim else (port,), name="emg-in", daemon=True)
        src.start()
        threading.Thread(target=self._publish_loop, name="emg-out", daemon=True).start()
        ACTIVE = self
        visuals.show("emg", "Bicep · live EMG", {"sim": self.sim},
                     "Simulator: hold SPACE (or 1-9) to flex · X pad off · U unplug" if self.sim else "ESP32 on a power bank · Wi-Fi only")

    def stop(self) -> None:
        global ACTIVE
        self.running = False
        if ACTIVE is self:
            ACTIVE = None
        visuals.hide()


ACTIVE: Optional[EmgLive] = None


def command(c: str, arg: str = "") -> bool:
    """POST /api/emg lands here (server.py)."""
    return ACTIVE.command(c, arg) if ACTIVE else False


def main(argv=None) -> int:
    from . import server
    ap = argparse.ArgumentParser(prog="python -m jarvis.hud.emg_live", description=__doc__.split("\n\n")[0])
    ap.add_argument("--sim", action="store_true", help="no hardware: a simulated bicep you flex from the page")
    ap.add_argument("--voice", action="store_true", help="Jarvis says the live lines (macOS say, voice Daniel)")
    ap.add_argument("--udp", type=int, default=UDP_PORT)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true")
    a = ap.parse_args(argv)
    try:
        url = server.start(a.port)
    except OSError:  # Jarvis is already running on 8765
        url = server.start(0)
    url += "?present"
    live = EmgLive(sim=a.sim, voice=a.voice)
    live.start(a.udp)
    print(f"HUD: {url}   ({'SIMULATOR' if a.sim else f'listening for the ESP32 on UDP {a.udp}'})")
    print("Keys on the page: R rest · M max · T target · P (no sim) filming layout · F full screen"
          + (" · SPACE/1-9 flex · X pad off · U unplug" if a.sim else ""))
    if not a.no_open:
        subprocess.run(["open", url], check=False)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        live.stop()
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
