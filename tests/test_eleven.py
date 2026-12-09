"""eleven.py: the ElevenLabs renderer, its say fallback, the rest periods and the credit log (no network)."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import numpy as np

from jarvis import eleven, tts


class FakeResp:
    def __init__(self, pcm: bytes, headers=None):
        self.buf = io.BytesIO(pcm)
        self.headers = headers or {}
        self.closed = False

    def read(self, n=-1):
        return self.buf.read(n)

    def close(self):
        self.closed = True


def pcm_tone(seconds=0.6, rate=22050):
    n = int(seconds * rate)
    x = 0.3 * np.sin(np.arange(n) * 2 * np.pi * 200 / rate)
    return (x * 32767).astype("<i2").tobytes()


def http_error(code, body):
    return urllib.error.HTTPError("https://api.elevenlabs.io/x", code, "err", {}, io.BytesIO(body.encode()))


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class Rig:
    def __init__(self, tmp: Path, responses, cap=0, day="2026-12-09"):
        self.tmp = tmp
        self.responses = list(responses)
        self.requests = []
        self.said = []
        self.clock = Clock()
        self.day = day
        self.usage = eleven.Usage(tmp / "usage.json", today=lambda: self.day)
        self.r = eleven.ElevenRenderer(self.say, tmp, key="k3y", voice="MwOamgNkhLHYg982V5m3",
                                       opener=self.open, usage=self.usage, clock=self.clock,
                                       today=lambda: self.day, daily_cap=cap)

    def open(self, req, timeout):
        self.requests.append((req, timeout))
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def say(self, text, i):
        self.said.append(text)
        p = self.tmp / f"say{i}.wav"
        eleven.write_wav(p, pcm_tone(0.4), 22050)
        secs, x = tts.wav_seconds(p)
        return p, secs, x


class ElevenRendererTest(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.tmp = Path(self._d.name)

    def tearDown(self):
        self._d.cleanup()

    def test_streams_pcm_into_a_wav_and_logs_usage(self):
        rig = Rig(self.tmp, [FakeResp(pcm_tone(0.6), {"character-cost": "11"})])
        path, secs, x, meta = rig.r("Hello, sir.", 0)
        self.assertEqual(meta["engine"], "eleven")
        self.assertAlmostEqual(secs, 0.6, places=2)
        self.assertEqual(len(x), int(0.6 * 22050))
        s2, x2 = tts.wav_seconds(path)               # a real WAV the player can play
        self.assertAlmostEqual(s2, secs, places=3)
        req, timeout = rig.requests[0]
        self.assertIn("/v1/text-to-speech/MwOamgNkhLHYg982V5m3/stream", req.full_url)
        self.assertIn("output_format=pcm_22050", req.full_url)
        self.assertEqual(req.get_method(), "POST")
        body = json.loads(req.data)
        self.assertEqual(body, {"text": "Hello, sir.", "model_id": "eleven_flash_v2_5"})
        self.assertEqual(req.get_header("Xi-api-key"), "k3y")
        self.assertLessEqual(timeout, 5)
        self.assertNotIn("voices", req.full_url)     # the key has no voices_read: never list voices
        day = rig.usage.day()
        self.assertEqual((day["chars"], day["requests"], day["cost_chars"]), (11, 1, 11))
        self.assertEqual(rig.said, [])

    def test_no_network_falls_back_to_say_and_rests(self):
        rig = Rig(self.tmp, [urllib.error.URLError("nodename nor servname provided")])
        path, secs, x, meta = rig.r("One.", 0)
        self.assertEqual(meta, {"engine": "say", "fallback": "network"})
        self.assertEqual(rig.said, ["One."])
        self.assertGreater(secs, 0)
        # resting: the next sentence doesn't wait for another timeout
        _, _, _, meta2 = rig.r("Two.", 1)
        self.assertEqual(meta2["engine"], "say")
        self.assertEqual(len(rig.requests), 1)
        # after the cooldown it tries again
        rig.clock.t += 61
        rig.responses.append(FakeResp(pcm_tone()))
        _, _, _, meta3 = rig.r("Three.", 2)
        self.assertEqual(meta3["engine"], "eleven")
        self.assertEqual(rig.usage.day()["fallbacks"], 2)

    def test_timeout_counts_as_offline(self):
        rig = Rig(self.tmp, [TimeoutError("timed out")])
        self.assertEqual(rig.r("Hi.", 0)[3]["fallback"], "network")

    def test_quota_exhausted_uses_say_until_tomorrow(self):
        body = json.dumps({"detail": {"status": "quota_exceeded", "message": "This request exceeds your quota."}})
        rig = Rig(self.tmp, [http_error(401, body)])
        self.assertEqual(rig.r("A.", 0)[3]["fallback"], "quota_exceeded")
        rig.clock.t += 3600 * 5
        self.assertEqual(rig.r("B.", 1)[3]["engine"], "say")
        self.assertEqual(len(rig.requests), 1)
        rig.day = "2026-12-10"
        rig.responses.append(FakeResp(pcm_tone()))
        self.assertEqual(rig.r("C.", 2)[3]["engine"], "eleven")

    def test_bad_key_uses_say_for_the_session(self):
        body = json.dumps({"detail": {"status": "invalid_api_key"}})
        rig = Rig(self.tmp, [http_error(401, body)])
        self.assertEqual(rig.r("A.", 0)[3]["fallback"], "auth_401_invalid_api_key")
        rig.clock.t += 10 ** 6
        rig.day = "2027-01-01"
        self.assertEqual(rig.r("B.", 1)[3]["engine"], "say")
        self.assertEqual(len(rig.requests), 1)

    def test_busy_and_server_errors_cool_down(self):
        rig = Rig(self.tmp, [http_error(429, '{"detail":{"status":"too_many_concurrent_requests"}}')])
        self.assertEqual(rig.r("A.", 0)[3]["fallback"], "busy")
        rig.clock.t += 21
        rig.responses.append(http_error(503, "down"))
        self.assertEqual(rig.r("B.", 1)[3]["fallback"], "server_503")
        rig.clock.t += 31
        rig.responses.append(FakeResp(pcm_tone()))
        self.assertEqual(rig.r("C.", 2)[3]["engine"], "eleven")

    def test_empty_audio_falls_back(self):
        rig = Rig(self.tmp, [FakeResp(b"")])
        self.assertEqual(rig.r("A.", 0)[3]["fallback"], "empty_audio")

    def test_daily_cap(self):
        rig = Rig(self.tmp, [FakeResp(pcm_tone()), FakeResp(pcm_tone())], cap=20)
        self.assertEqual(rig.r("x" * 25, 0)[3]["engine"], "eleven")
        self.assertEqual(rig.r("More.", 1)[3]["fallback"], "daily_cap")
        rig.day = "2026-12-10"
        self.assertEqual(rig.r("New day.", 2)[3]["engine"], "eleven")

    def test_no_key_never_calls_the_api(self):
        rig = Rig(self.tmp, [])
        rig.r.key = ""
        self.assertEqual(rig.r("A.", 0)[3]["fallback"], "no_key")
        self.assertEqual(rig.requests, [])

    def test_usage_summary(self):
        u = eleven.Usage(self.tmp / "u.json", today=lambda: "2026-12-09")
        u.add(chars=120)
        u.add(chars=30, cost=15)
        u.add(fallback="network")
        d = u.day()
        self.assertEqual((d["chars"], d["cost_chars"], d["requests"], d["fallbacks"]), (150, 135, 2, 1))
        self.assertIn("2026-12-09: 135 characters billed in 2 requests, 1 sentences fell back", u.summary())


class EngineChoiceTest(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "abc", "JARVIS_TTS_ENGINE": "", "JARVIS_VOICE_ID": ""}):
            self.assertEqual(eleven.engine(), "eleven")
            self.assertEqual(eleven.voice_id(), "MwOamgNkhLHYg982V5m3")
            self.assertEqual(eleven.model_id(), "eleven_flash_v2_5")
            self.assertIsInstance(tts.make_renderer("Daniel", 185), eleven.ElevenRenderer)
        with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "abc", "JARVIS_TTS_ENGINE": "say"}):
            self.assertEqual(eleven.engine(), "say")
            self.assertIsInstance(tts.make_renderer("Daniel", 185), tts.SayRenderer)
        with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "", "JARVIS_TTS_ENGINE": ""}):
            self.assertEqual(eleven.engine(), "say")
        with mock.patch.dict(os.environ, {"JARVIS_VOICE_ID": "abcDEF123"}):
            self.assertEqual(eleven.voice_id(), "abcDEF123")


class SpeakerWithElevenTest(unittest.TestCase):
    """The whole pipeline: render ahead with ElevenLabs, fall back mid-reply, engine in the speech log."""

    def test_fallback_mid_reply_is_logged_and_still_spoken(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            rig = Rig(tmp, [FakeResp(pcm_tone(0.5)), urllib.error.URLError("offline")])
            played = []
            t = [0.0]

            def play(path):
                secs, _ = tts.wav_seconds(path)
                played.append(Path(path).name)
                t[0] += secs + 0.02
                return 0
            log = tts.SpeechLog(tmp / "speech.jsonl")
            sp = tts.Speaker("Daniel", 185, render=rig.r, play=play, direct=lambda s: 0, tap=lambda: object(),
                             clock=lambda: t[0], log=log, retry=True, ctx=lambda: {})
            res = sp.speak("Good evening, sir. The network just dropped. I'm still talking.")
            self.assertEqual(res["cuts"], 0)
            self.assertEqual(res["engines"], ["eleven", "say", "say"])
            recs = [r for r in log.recent() if r.get("kind") == "chunk"]
            self.assertEqual([r.get("engine") for r in recs], ["eleven", "say", "say"])
            self.assertEqual(recs[1]["fallback"], "network")
            self.assertTrue(played[0].startswith("el"))
            summary = tts.summarize(recs)
            self.assertIn("ElevenLabs voiced 1", summary)
            self.assertIn("Fell back to say for", summary)


if __name__ == "__main__":
    unittest.main()
