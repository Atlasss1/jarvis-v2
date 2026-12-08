"""EMG signal logic for Mark I (copied from ~/jarvis-nightshift/projects/exoskeleton/emg/emg_core.py; keep them in step) (Episode 2: the nervous system). Pure Python, no hardware, fully unit-tested.

The same rules the motor firmware will use in Episode 3, so what the HUD shows today is what the arm will do:
  - calibration: REST (relaxed, 3 s) is 0 %, MAX (hardest flex, 3 s) is 100 %
  - dead band: under 10 % of your max counts as rest, so a twitch never moves the arm
  - proportional: 10 % → 0 Nm ... 100 % → 18 Nm (the gym cap), linear
  - rate limit: assist rises at most 40 Nm/s (it can drop to zero instantly)
  - fail-safe: assist is ZERO whenever the signal can't be trusted:
        NO DATA      no packet for 100 ms (Wi-Fi dropped, power bank unplugged, ESP32 crashed)
        SIGNAL LOST  flat at zero (a wire is off) or pinned at the top of the ADC (pad off / short)
        UNCALIBRATED no REST/MAX yet

Input: a generic EMG module's envelope (filtered on the ESP32) as 12-bit counts (0-4095), sent in packets of
samples over UDP (see firmware/emg_stream/emg_stream.ino).
"""
from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field

ADC_MAX = 4095
DEAD_BAND_PCT = 10.0
ASSIST_CAP_NM = 18.0
NO_DATA_S = 0.10
FLAT_WINDOW_S = 0.5
FLAT_STD = 2.0          # ADC counts: a live sensor at rest still wobbles more than this
FLAT_LEVEL = 25         # ...and sits above this (a disconnected wire reads ~0)
RAIL_LEVEL = 0.97 * ADC_MAX
RAIL_WINDOW_S = 0.1
RATE_LIMIT_NM_S = 40.0  # assist can only RISE this fast (README safety rule 3); it can always drop to 0 at once
CAL_SECONDS = 3.0
MIN_SPAN = 60           # ADC counts between REST and MAX, or the calibration is rejected


def assist_nm(pct: float, cap: float = ASSIST_CAP_NM, dead_band: float = DEAD_BAND_PCT) -> float:
    """Effort % (0-100) -> assist torque. Zero inside the dead band, then linear up to the cap."""
    if pct <= dead_band:
        return 0.0
    return min(cap, (min(pct, 100.0) - dead_band) / (100.0 - dead_band) * cap)


@dataclass
class Calibration:
    rest: float | None = None
    max: float | None = None

    @property
    def ready(self) -> bool:
        return (self.rest is not None and self.max is not None and self.max - self.rest >= MIN_SPAN
                and not self.saturated)

    @property
    def saturated(self) -> bool:
        """MAX at the top of the ADC: a pulled pad would then look like a real flex. Turn the sensor gain down."""
        return self.max is not None and self.max >= 0.95 * RAIL_LEVEL

    def pct(self, v: float) -> float:
        if not self.ready:
            return 0.0
        return max(0.0, min(100.0, (v - self.rest) / (self.max - self.rest) * 100.0))


@dataclass
class Reading:
    t: float
    value: float          # smoothed ADC counts
    pct: float            # effort 0-100 (0 if uncalibrated)
    assist: float         # Nm the motor would give (0 on any fault)
    state: str            # "OK" | "NO DATA" | "SIGNAL LOST" | "UNCALIBRATED"
    detail: str = ""


@dataclass
class EmgProcessor:
    smooth: float = 0.35                       # EMA weight of each new sample (light: the ESP32 already filters it)
    cal: Calibration = field(default_factory=Calibration)
    _hist: deque = field(default_factory=lambda: deque(maxlen=4000))  # (t, raw)
    _ema: float | None = None
    _last_packet: float | None = None
    _recording: str | None = None               # "rest" | "max" while calibrating
    _rec_until: float = 0.0
    _rec_vals: list = field(default_factory=list)
    _assist: float = 0.0
    _assist_t: float | None = None

    # ------------------------------------------------------------------ input
    def feed(self, samples, t_end: float, rate_hz: float = 500.0) -> None:
        """A packet of raw ADC samples whose last sample was taken at t_end (seconds, Mac clock)."""
        n = len(samples)
        for i, raw in enumerate(samples):
            t = t_end - (n - 1 - i) / rate_hz
            raw = float(max(0, min(ADC_MAX, raw)))
            self._hist.append((t, raw))
            self._ema = raw if self._ema is None else self._ema + self.smooth * (raw - self._ema)
            if self._recording and t <= self._rec_until:
                self._rec_vals.append(self._ema)
        self._last_packet = t_end
        if self._recording and t_end >= self._rec_until:
            self._finish_calibration()

    # ------------------------------------------------------------ calibration
    def start_calibration(self, which: str, now: float, seconds: float = CAL_SECONDS) -> None:
        if which not in ("rest", "max"):
            raise ValueError("calibrate 'rest' or 'max'")
        self._recording, self._rec_until, self._rec_vals = which, now + seconds, []

    @property
    def calibrating(self) -> str | None:
        return self._recording

    def _finish_calibration(self) -> None:
        vals, which = sorted(self._rec_vals), self._recording
        self._recording, self._rec_vals = None, []
        if not vals:
            return
        if which == "rest":
            self.cal.rest = statistics.fmean(vals)
        else:
            self.cal.max = vals[int(0.95 * (len(vals) - 1))]   # 95th percentile: ignore one spike

    # ----------------------------------------------------------------- output
    def _window(self, now: float, seconds: float):
        return [r for (t, r) in self._hist if now - seconds <= t <= now]

    def reading(self, now: float) -> Reading:
        r = self._raw_reading(now)
        if r.state != "OK":
            self._assist, self._assist_t = 0.0, now
            return r
        dt = 0.0 if self._assist_t is None else max(0.0, now - self._assist_t)
        r.assist = min(r.assist, self._assist + RATE_LIMIT_NM_S * dt)
        self._assist, self._assist_t = r.assist, now
        return r

    def _raw_reading(self, now: float) -> Reading:
        v = self._ema or 0.0
        if self._last_packet is None or now - self._last_packet > NO_DATA_S:
            gap = "never" if self._last_packet is None else f"{(now - self._last_packet) * 1000:.0f} ms"
            return Reading(now, v, 0.0, 0.0, "NO DATA", f"last packet: {gap}")
        flat = self._window(self._last_packet, FLAT_WINDOW_S)
        if len(flat) >= 20 and statistics.pstdev(flat) < FLAT_STD and statistics.fmean(flat) < FLAT_LEVEL:
            return Reading(now, v, 0.0, 0.0, "SIGNAL LOST", "flat at zero: a wire or the sensor is off")
        rail = self._window(self._last_packet, RAIL_WINDOW_S)
        if len(rail) >= 10 and min(rail) >= RAIL_LEVEL:
            return Reading(now, v, 0.0, 0.0, "SIGNAL LOST", "pinned at the top: a pad is off or shorted")
        if self.cal.saturated:
            return Reading(now, v, 0.0, 0.0, "UNCALIBRATED", "MAX hit the top of the range: turn the sensor gain down, redo MAX")
        if not self.cal.ready:
            return Reading(now, v, 0.0, 0.0, "UNCALIBRATED", "calibrate REST, then MAX")
        pct = self.cal.pct(v)
        return Reading(now, v, pct, assist_nm(pct), "OK")
