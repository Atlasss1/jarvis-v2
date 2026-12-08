"""Live EMG on the HUD (jarvis/hud/emg_live.py): packets in, readings out, commands, the fail-safe, the visual kind."""
import random
import subprocess
import unittest
from pathlib import Path

from jarvis.hud import emg_live, visuals
from jarvis.hud.bus import bus


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def run(live, clock, flex, seconds, rng):
    live.sim_flex = flex
    for _ in range(int(seconds * 50)):
        clock.t += 0.02
        pkt = live.sim_packet(rng)
        if pkt:
            live.feed(pkt)
        live.snapshot()


class EmgLiveTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.rng, self.said = Clock(), random.Random(3), []
        self.live = emg_live.EmgLive(sim=True, voice=True, say=self.said.append, clock=self.clock)

    def test_parse(self):
        self.assertEqual(emg_live.EmgLive.parse(b"7,1234,1,2,3\n"), [1.0, 2.0, 3.0])
        self.assertIsNone(emg_live.EmgLive.parse(b"hello"))
        self.assertIsNone(emg_live.EmgLive.parse(b"\xff\xfe"))
        self.assertIsNone(emg_live.EmgLive.parse(b"1,2,-5"))

    def test_no_data_until_packets(self):
        self.assertEqual(self.live.snapshot()["state"], "NO DATA")

    def test_calibrate_flex_and_voice(self):
        run(self.live, self.clock, 0.0, 0.5, self.rng)
        self.assertIn("Signal acquired, sir.", self.said)
        self.assertEqual(self.live.snapshot()["state"], "UNCALIBRATED")
        self.live.command("rest")
        run(self.live, self.clock, 0.0, 3.3, self.rng)
        run(self.live, self.clock, 1.0, 1.0, self.rng)
        self.live.command("max")
        run(self.live, self.clock, 1.0, 3.3, self.rng)
        self.assertIn("Zero set.", self.said)
        self.assertIn("One hundred set.", self.said)
        run(self.live, self.clock, 0.5, 2.0, self.rng)
        s = self.live.snapshot()
        self.assertEqual(s["state"], "OK")
        self.assertTrue(30 < s["pct"] < 70, s["pct"])
        self.assertTrue(0 < s["assist"] <= 18)
        self.assertEqual(s["type"], "emg")
        # pad off: pinned at the top -> SIGNAL LOST, assist 0
        self.live.command("sim_fault", "pull")
        run(self.live, self.clock, 0.5, 0.5, self.rng)
        s = self.live.snapshot()
        self.assertEqual((s["state"], s["assist"]), ("SIGNAL LOST", 0.0))
        self.assertIn("Signal lost. Assist zero.", self.said)
        # unplug: no packets -> NO DATA, assist 0
        self.live.command("sim_fault", "unplug")
        run(self.live, self.clock, 0.5, 0.5, self.rng)
        s = self.live.snapshot()
        self.assertEqual((s["state"], s["assist"]), ("NO DATA", 0.0))

    def test_target_cycles(self):
        seen = []
        for _ in range(4):
            self.live.command("target")
            seen.append(self.live.target)
        self.assertEqual(seen, [25, 50, 75, None])

    def test_sim_commands_ignored_without_sim(self):
        real = emg_live.EmgLive(sim=False, clock=self.clock)
        self.assertFalse(real.command("sim_flex", "1"))
        self.assertFalse(real.command("nonsense"))
        self.assertFalse(emg_live.command("rest") if emg_live.ACTIVE is None else False)

    def test_visual_kind(self):
        v = visuals.build("emg", "Bicep", {"sim": True, "junk": "<script>"})
        self.assertEqual(v["content"], {"sim": True})

    def test_bus_stream_not_stored(self):
        q = bus.subscribe()
        try:
            bus.stream({"type": "emg", "pct": 5})
            types = [q.get_nowait()["type"] for _ in range(q.qsize())]
            self.assertEqual(types[-1], "emg")  # (a new subscriber gets a snapshot first)
        finally:
            bus.unsubscribe(q)
        self.assertNotIn("emg", bus.panels)

    def test_browser_code_parses(self):
        jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
        if not jsc.exists():
            self.skipTest("no JavaScriptCore")
        js = Path(visuals.STATIC / "visuals.js")
        out = subprocess.run([str(jsc), "-e", f"load('{js}'); if (typeof globalThis.HudVisuals.emg !== 'function') throw 1;"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)


if __name__ == "__main__":
    unittest.main()
