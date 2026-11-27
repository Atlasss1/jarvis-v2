"""Synthetic checks for jarvis.aec.   Run:  .venv/bin/python -m unittest discover -s tests"""
import unittest

import numpy as np

from jarvis.aec import EchoCanceller

RATE = 16000
BLOCK = 1280


def room(ref, delay, seed=0):
    rng = np.random.default_rng(seed)
    tail = rng.standard_normal(2000) * np.exp(-np.arange(2000) / 400) * 0.2
    tail[0] = 1
    h = np.concatenate([np.zeros(delay), tail])
    return np.convolve(ref, h)[: len(ref)] * 0.5


def run(mic, ref, **kw):
    aec = EchoCanceller(**kw)
    out = np.concatenate([aec.process(mic[i:i + BLOCK], ref[i:i + BLOCK]) for i in range(0, len(mic), BLOCK)])
    lat = 2 * aec.N
    return np.concatenate([out[lat:], np.zeros(lat)]), aec


def db(x):
    return 10 * np.log10(np.mean(np.square(x)) + 1e-20)


class EchoCancellerTest(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(7)

    def test_removes_echo(self):
        ref = self.rng.standard_normal(6 * RATE) * 0.05
        mic = room(ref, 600)
        out, _ = run(mic, ref, suppress=False)
        self.assertGreater(db(mic[4 * RATE:]) - db(out[4 * RATE:]), 25)

    def test_finds_long_delay(self):
        ref = self.rng.standard_normal(8 * RATE) * 0.05
        mic = room(ref, 6400)                    # 400 ms: longer than the filter
        out, aec = run(mic, ref)
        self.assertAlmostEqual(aec.delay, 6400 - aec.N // 2, delta=aec.N // 4)
        self.assertGreater(db(mic[6 * RATE:]) - db(out[6 * RATE:]), 20)

    def test_keeps_near_end_voice(self):
        ref = self.rng.standard_normal(8 * RATE) * 0.05
        t = np.arange(8 * RATE) / RATE
        voice = 0.05 * np.sin(2 * np.pi * 220 * t) * (np.sin(2 * np.pi * 3 * t) > 0) * (t > 5)
        mic = room(ref, 500) + voice
        out, _ = run(mic, ref)
        seg = slice(5 * RATE, 8 * RATE)
        kept = np.dot(out[seg], voice[seg]) / np.dot(voice[seg], voice[seg])
        self.assertGreater(kept, 0.6)            # voice survives double talk (within ~4 dB)

    def test_silent_reference_passes_mic_through(self):
        mic = self.rng.standard_normal(2 * RATE) * 0.01
        out, _ = run(mic, np.zeros_like(mic))
        self.assertLess(abs(db(out[RATE:]) - db(mic[RATE:])), 1.0)

    def test_any_block_size_and_finite(self):
        aec = EchoCanceller()
        for n in (1, 100, 1280, 333, 4096):
            out = aec.process(self.rng.standard_normal(n) * 0.1, self.rng.standard_normal(n) * 0.1)
            self.assertEqual(len(out), n)
            self.assertTrue(np.all(np.isfinite(out)))


if __name__ == "__main__":
    unittest.main()
