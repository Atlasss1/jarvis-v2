"""Echo-cancelled mic plumbing (echo.py + voice.py), with a stand-in for the jarvis-audio helper.

Run:  python -m unittest discover -s tests -t .
"""
import os
import queue
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from jarvis import echo, native, voice

RATE = 16000

HELPER = textwrap.dedent('''\
    import json, os, sys, time
    import numpy as np
    if os.environ.get("FAKE_FAIL"):
        sys.stderr.write(json.dumps({"event": "error", "message": "no permission"}) + "\\n"); sys.exit(1)
    data = np.fromfile(os.environ["FAKE_STREAM"], dtype=np.float32)
    sys.stderr.write(json.dumps({"event": "started", "mic": "Test Mic", "output": "Test Speakers"}) + "\\n")
    sys.stderr.flush()
    out, blk, i = sys.stdout.buffer, 1280 * 2, 0
    limit = int(float(os.environ.get("FAKE_BLOCKS", "1000000")))
    while i // blk < limit:
        chunk = data[i:i + blk] if i < len(data) else np.zeros(blk, np.float32)
        out.write(np.pad(chunk, (0, blk - len(chunk))).astype(np.float32).tobytes()); out.flush()
        i += blk
        time.sleep(0.01)
''')


def room(seconds=8.0, talk_at=4.0, seed=0):
    """Music-like reference, its echo at the mic, and a 'voice' that starts at talk_at."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    noise = np.convolve(rng.standard_normal(n), np.ones(8) / 8, "same")
    ref = 0.3 * noise * (0.6 + 0.4 * np.sin(2 * np.pi * 2 * t))
    h = np.zeros(1200)
    h[320] = 0.6  # 20 ms acoustic delay
    h[320:] += rng.standard_normal(880) * np.exp(-np.arange(880) / 150) * 0.05
    mic_echo = np.convolve(ref, h)[:n]
    near = np.zeros(n)
    s = int(talk_at * RATE)
    near[s:] = 0.05 * np.sin(2 * np.pi * 220 * t[s:]) * (1 + np.sin(2 * np.pi * 3 * t[s:]))
    return mic_echo + near, ref, near


class EchoPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="jarvis-echo-test-"))
        (cls.dir / "helper.py").write_text(HELPER)
        sh = cls.dir / "helper"
        sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{cls.dir / "helper.py"}"\n')
        sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
        cls.helper = sh
        mic, ref, near = room()
        cls.near = near
        np.stack([mic, ref], 1).astype(np.float32).tofile(cls.dir / "stream.raw")

    def setUp(self):
        self.patches = [mock.patch.object(native, "build", lambda name="jarvis_audio": self.helper),
                        mock.patch.dict(os.environ, {"FAKE_STREAM": str(self.dir / "stream.raw")})]
        for p in self.patches:
            p.start()
        os.environ.pop("FAKE_FAIL", None)
        os.environ.pop("FAKE_BLOCKS", None)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_cancels_echo_and_keeps_voice(self):
        aec = echo.SystemAudioAEC()
        self.assertTrue(aec.start(timeout=20), aec.error)
        mic, out = [], []
        try:
            with aec.subscribe(raw=True) as q:
                while len(mic) * 1280 < 8 * RATE:
                    m, _r, o = q.get(timeout=5)
                    mic.append(m), out.append(o)
        finally:
            aec.stop()
        mic, out = np.concatenate(mic), np.concatenate(out)
        db = lambda x: 10 * np.log10(np.mean(x ** 2) + 1e-12)  # noqa: E731
        # Subscribing starts at the first block after start(), so locate the talk start by level.
        echo_only = slice(int(2.0 * RATE), int(3.4 * RATE))
        self.assertGreater(db(mic[echo_only]) - db(out[echo_only]), 15, "echo should drop by > 15 dB")
        self.assertFalse(aec.running)

    def test_failed_start_falls_back_to_plain_mic(self):
        os.environ["FAKE_FAIL"] = "1"
        ears = voice.Ears.__new__(voice.Ears)
        ears.echo, ears.wake = None, None
        msg = ears.set_echo_cancellation(True)
        self.assertIn("couldn't start", msg)
        self.assertIn("no permission", msg)
        self.assertIsNone(ears.echo)

    def test_helper_dying_switches_to_plain_mic(self):
        os.environ["FAKE_BLOCKS"] = "30"  # ~2.4 s of audio, then the helper exits
        ears = voice.Ears.__new__(voice.Ears)
        ears.echo, ears.wake = None, None
        self.assertIn("is on", ears.set_echo_cancellation(True))
        plain = []

        class FakeStream:
            def __init__(self, callback=None, **kw):
                self.cb = callback

            def start(self):
                plain.append(self)
                self.cb(np.full((1280, 1), 0.123, np.float32))

            def stop(self):
                pass

            def close(self):
                pass

        got = []
        with mock.patch.object(voice.sd, "InputStream", FakeStream):
            with ears._blocks() as q:
                for _ in range(80):
                    block = q.get()
                    got.append(block)
                    if np.allclose(block, 0.123):
                        break
        self.assertTrue(plain, "should have opened the plain mic after the helper stopped")
        self.assertTrue(np.allclose(got[-1], 0.123))
        ears.set_echo_cancellation(False)

    def test_wake_word_gets_cleaned_int16_blocks(self):
        ears = voice.Ears.__new__(voice.Ears)
        ears.echo = None
        self.assertIn("is on", ears.set_echo_cancellation(True))
        seen = []

        class FakeWake:
            def predict(self, block):
                seen.append(block)
                return {"hey_jarvis": 0.9 if len(seen) >= 5 else 0.0}

            def reset(self):
                pass

        ears.wake, ears.wake_threshold = FakeWake(), 0.5
        try:
            self.assertTrue(ears.wait_for_wake_word())
        finally:
            ears.set_echo_cancellation(False)
        self.assertEqual(len(seen), 5)
        self.assertTrue(all(b.dtype == np.int16 and b.shape == (1280,) for b in seen))

    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_ECHO_CANCEL", None)
            self.assertFalse(echo.enabled_in_env())
        with mock.patch.dict(os.environ, {"JARVIS_ECHO_CANCEL": "on"}):
            self.assertTrue(echo.enabled_in_env())

    def test_voice_tool_without_voice_input(self):
        from jarvis.tools import registry
        with mock.patch.object(voice, "current", None):
            self.assertIn("typing mode", registry.run("echo_cancellation", {"action": "on"}))
        from jarvis.auto import llm
        self.assertNotIn("echo_cancellation", llm.SAFE_TOOLS)


if __name__ == "__main__":
    unittest.main()
