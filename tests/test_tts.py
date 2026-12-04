"""tts.py: sentence rendering pipeline, cut-out detection and the speech log (no audio needed)."""
import json
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from jarvis import tts


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def write_wav(path: Path, seconds: float, rate: int = 22050, loud: bool = True) -> np.ndarray:
    n = int(seconds * rate)
    x = (0.3 * np.sin(np.arange(n) * 2 * np.pi * 220 / rate)) if loud else np.zeros(n)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((x * 32767).astype("<i2").tobytes())
    return x.astype(np.float32)


class Rig:
    """A Speaker wired to fakes: rendering writes real WAVs; 'playing' advances a fake clock."""

    def __init__(self, tmp: Path, play_fraction=None, render_fails=(), tap=None, retry=True):
        self.tmp, self.clock, self.played, self.direct = tmp, FakeClock(), [], []
        self.play_fraction = play_fraction or (lambda i, n: 1.0)
        self.render_fails = set(render_fails)
        self.secs = {}
        self.log = tts.SpeechLog(tmp / "speech.jsonl")
        self.sp = tts.Speaker("Daniel", 185, render=self.render, play=self.play, direct=self.say_direct,
                              tap=tap or (lambda: object()), clock=self.clock, log=self.log, retry=retry,
                              ctx=lambda: {"load1": 1.5, "output": "iMac Speakers"})

    def render(self, text, i):
        if i in self.render_fails:
            return None, 0.0, None
        secs = 0.5 + len(text) / 15.0        # roughly speaking pace
        path = self.tmp / f"c{i}.wav"
        x = write_wav(path, secs)
        self.secs[str(path)] = secs
        return path, secs, x

    def play(self, path):
        n = sum(1 for p in self.played if p == str(path))
        self.played.append(str(path))
        self.clock.t += self.secs[str(path)] * self.play_fraction(len(self.played) - 1, n) + 0.05
        return 0

    def say_direct(self, text):
        self.direct.append(text)
        self.clock.t += 1.0
        return 0


class SplitSentences(unittest.TestCase):
    def test_sentences_kept_whole_with_punctuation(self):
        got = tts.split_sentences("Here's the plan, sir. We're building one powered elbow first! Ready?  Yes.")
        self.assertEqual(got, ["Here's the plan, sir.", "We're building one powered elbow first!", "Ready? Yes."])

    def test_long_sentences_split_at_commas_then_spaces(self):
        long = "Safety first, " + ", ".join(f"item number {i}" for i in range(40)) + "."
        got = tts.split_sentences(long, max_chars=120)
        self.assertTrue(all(len(c) <= 121 for c in got), [len(c) for c in got])
        self.assertEqual(" ".join(got).replace("  ", " "), long)
        self.assertEqual(tts.split_sentences("x" * 300, max_chars=100), ["x" * 100, "x" * 100, "x" * 100])

    def test_abbreviations_and_numbers_dont_split_midway(self):
        self.assertEqual(tts.split_sentences("It adds 18.5 newton-meters. That's about 12 lb."),
                         ["It adds 18.5 newton-meters.", "That's about 12 lb."])
        self.assertEqual(tts.split_sentences(""), [])
        self.assertEqual(tts.split_sentences("   "), [])


class Checks(unittest.TestCase):
    def test_ended_early(self):
        self.assertFalse(tts.ended_early(3.0, 3.1))
        self.assertFalse(tts.ended_early(3.0, 2.7))     # afplay timing slack
        self.assertTrue(tts.ended_early(3.0, 1.2))      # stopped mid-sentence
        self.assertFalse(tts.ended_early(0.2, 0.0))     # too short to judge

    def test_dropout_found_when_tap_goes_silent_mid_speech(self):
        file_db = [-20.0] * 50                           # 4 s of speech
        tap = [-25.0] * 50
        self.assertIsNone(tts.find_dropout(file_db, tap))
        tap[20:28] = [-90.0] * 8                         # 640 ms of nothing on the system tap
        d = tts.find_dropout(file_db, tap)
        self.assertEqual(d, {"at_s": 1.6, "silent_s": 0.64})

    def test_natural_pauses_and_latency_are_not_dropouts(self):
        file_db = [-20.0] * 20 + [-80.0] * 10 + [-20.0] * 20   # an 800 ms pause between words
        tap = [-25.0] * 20 + [-90.0] * 10 + [-25.0] * 20
        self.assertIsNone(tts.find_dropout(file_db, tap))
        # the tap starts 160 ms late and ends 160 ms late: not a dropout either
        tap = [-90.0] * 2 + [-25.0] * 48
        self.assertIsNone(tts.find_dropout([-20.0] * 50, tap))
        self.assertIsNone(tts.find_dropout([], []))

    def test_block_db(self):
        x = np.concatenate([np.zeros(1000), 0.5 * np.ones(1000)])
        db = tts.block_db(x, 1000)
        self.assertLess(db[0], -100)
        self.assertAlmostEqual(db[1], 10 * np.log10(0.25), places=3)


class SpeakerPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def records(self, rig):
        return [r for r in rig.log.recent() if r.get("kind") == "chunk"]

    def test_renders_each_sentence_and_plays_in_order(self):
        rig = Rig(self.tmp)
        out = rig.sp.speak("First sentence here. Second sentence here. Third one.")
        self.assertEqual(out, {"chunks": 3, "cuts": 0, "retried": 0})
        self.assertEqual(rig.played, [str(self.tmp / f"c{i}.wav") for i in range(3)])
        recs = self.records(rig)
        self.assertEqual([r["i"] for r in recs], [0, 1, 2])
        self.assertTrue(all(r["mode"] == "render" and "cut" not in r for r in recs))
        self.assertTrue(all(r["output"] == "iMac Speakers" and r["load1"] == 1.5 for r in recs))
        self.assertEqual(len({r["utter"] for r in recs}), 1)

    def test_early_stop_is_logged_and_replayed_once(self):
        # the 2nd sentence stops at 30% the first time it plays (device hiccup / killed)
        rig = Rig(self.tmp, play_fraction=lambda k, n: 0.3 if (k == 1 and n == 0) else 1.0)
        with mock.patch("builtins.print"):
            out = rig.sp.speak("First sentence here. Second sentence that gets cut. Third one.")
        self.assertEqual(out["cuts"], 1)
        self.assertEqual(out["retried"], 1)
        self.assertEqual(len(rig.played), 4)
        self.assertEqual(rig.played[1], rig.played[2])            # the cut sentence, again
        recs = self.records(rig)
        cut = [r for r in recs if r.get("cut")]
        self.assertEqual(len(cut), 1)
        self.assertEqual(cut[0]["cut"], "early_exit")
        self.assertLess(cut[0]["wall_s"], cut[0]["expected_s"])
        self.assertTrue([r for r in recs if r.get("retry")])
        self.assertIn("1 cut out", tts.summarize(rig.log.recent()))
        self.assertIn("early_exit", tts.summarize(rig.log.recent()))

    def test_no_replay_when_retry_is_off(self):
        rig = Rig(self.tmp, play_fraction=lambda k, n: 0.3 if k == 0 else 1.0, retry=False)
        with mock.patch("builtins.print"):
            out = rig.sp.speak("Only sentence, cut short this time.")
        self.assertEqual((out["cuts"], out["retried"], len(rig.played)), (1, 0, 1))

    def test_render_failure_falls_back_to_plain_say(self):
        rig = Rig(self.tmp, render_fails={1})
        out = rig.sp.speak("First sentence here. Second sentence here. Third one.")
        self.assertEqual(out["cuts"], 0)
        self.assertEqual(rig.direct, ["Second sentence here."])
        self.assertEqual(len(rig.played), 2)
        self.assertEqual([r["mode"] for r in self.records(rig)], ["render", "direct", "render"])

    def test_dropout_from_the_system_tap(self):
        class Tap:     # the system-audio tap hears the speech, then nothing for 0.8 s
            def start(self):
                return self

            def stop(self):
                lv = [-25.0] * 60
                lv[15:25] = [-95.0] * 10
                return lv
        rig = Rig(self.tmp, tap=Tap)
        with mock.patch("builtins.print"):
            out = rig.sp.speak("A sentence long enough to hear a dropout in the middle of it, sir.")
        self.assertEqual(out["cuts"], 1)
        self.assertEqual(out["retried"], 0)                       # dropouts are logged, not replayed
        rec = self.records(rig)[0]
        self.assertEqual(rec["cut"], "dropout")
        self.assertEqual(rec["dropout"]["silent_s"], 0.8)
        self.assertIn("went silent", tts.summarize(rig.log.recent()))

    def test_stop_ends_speech_without_counting_a_cut(self):
        rig = Rig(self.tmp)
        orig = rig.play

        def play(path):
            rc = orig(path)
            rig.sp.stop()            # Ctrl-C while the first sentence plays
            rig.clock.t -= 1.0       # ...so it "ended early"
            return rc
        rig.sp.player = play
        out = rig.sp.speak("First sentence here. Second sentence here. Third one.")
        self.assertEqual(out["cuts"], 0)
        self.assertEqual(len(rig.played), 1)
        self.assertTrue(self.records(rig)[0].get("stopped"))

    def test_empty_text(self):
        rig = Rig(self.tmp)
        self.assertEqual(rig.sp.speak(""), {"chunks": 0, "cuts": 0, "retried": 0})
        self.assertEqual(rig.played, [])


class LogAndRendering(unittest.TestCase):
    def test_log_rotates_and_survives_garbage(self):
        tmp = Path(tempfile.mkdtemp())
        log = tts.SpeechLog(tmp / "s.jsonl", max_bytes=200)
        for i in range(20):
            log.write({"kind": "chunk", "i": i, "text": "x" * 20})
        self.assertTrue((tmp / "s.jsonl.1").exists())
        with (tmp / "s.jsonl").open("a") as f:
            f.write("not json\n")
        self.assertTrue(all("i" in r for r in log.recent()))
        self.assertEqual(tts.summarize([]), "No speech logged yet.")
        tts.SpeechLog(Path("/nonexistent/dir/x.jsonl")).write({"a": 1})   # never raises

    def test_wav_seconds(self):
        tmp = Path(tempfile.mkdtemp())
        write_wav(tmp / "a.wav", 1.5)
        secs, x = tts.wav_seconds(tmp / "a.wav")
        self.assertAlmostEqual(secs, 1.5, places=3)
        self.assertEqual(len(x), int(1.5 * 22050))
        (tmp / "empty.wav").write_bytes(b"")
        self.assertEqual(tts.wav_seconds(tmp / "empty.wav"), (0.0, None))
        write_wav(tmp / "zero.wav", 0)
        self.assertEqual(tts.wav_seconds(tmp / "zero.wav")[0], 0.0)

    def test_wav_seconds_reads_extensible_headers(self):
        # Core Audio can write WAVE_FORMAT_EXTENSIBLE plus extra chunks; the stdlib reader may refuse those
        import struct
        tmp = Path(tempfile.mkdtemp())
        rate, n = 22050, 22050
        pcm = (0.2 * np.sin(np.arange(n) / 10) * 32767).astype("<i2").tobytes()
        fmt = struct.pack("<HHIIHHHHIH14s", 0xFFFE, 1, rate, rate * 2, 2, 16, 22, 16, 4, 1, b"\x00" * 14)
        chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"FLLR" + struct.pack("<I", 6) + b"\x00" * 6
        chunks += b"data" + struct.pack("<I", len(pcm)) + pcm
        path = tmp / "ext.wav"
        path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks)
        secs, x = tts.wav_seconds(path)
        self.assertAlmostEqual(secs, 1.0, places=2)
        self.assertEqual(len(x), n)
        bad = tmp / "bad.wav"
        bad.write_bytes(b"not a wav")
        self.assertEqual(tts.wav_seconds(bad), (0.0, None))

    def test_say_renderer_reports_failure_as_none(self):
        r = tts.SayRenderer("Daniel", 185, folder=Path(tempfile.mkdtemp()))
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1)):
            self.assertEqual(r("hello", 0), (None, 0.0, None))
        with mock.patch("subprocess.run", side_effect=OSError("no say")):
            self.assertEqual(r("hello", 0), (None, 0.0, None))

    def test_playback_mode_env(self):
        with mock.patch.dict("os.environ", {"JARVIS_TTS_PLAYBACK": "direct"}):
            self.assertEqual(tts.playback_mode(), "direct")
        with mock.patch.dict("os.environ", {"JARVIS_TTS_PLAYBACK": "bogus"}):
            self.assertEqual(tts.playback_mode(), "render")

    def test_mouth_uses_the_speaker_and_direct_mode_still_works(self):
        from jarvis import voice
        with mock.patch.dict("os.environ", {"JARVIS_TTS_PLAYBACK": "render"}):
            m = voice.Mouth()
        self.assertIsNotNone(m.speaker)
        m.speaker = mock.Mock()
        m.say("Hello **there**, sir.")
        m.speaker.speak.assert_called_once_with("Hello there, sir.")
        with mock.patch.dict("os.environ", {"JARVIS_TTS_PLAYBACK": "direct"}):
            d = voice.Mouth()
        self.assertIsNone(d.speaker)
        with mock.patch("subprocess.run") as run:
            d.say("Hi.")
        self.assertEqual(run.call_args[0][0][:1], ["say"])

    def test_context_reports_echo_restart(self):
        from jarvis import voice
        echo = mock.Mock(healthy=True, running=True, info={"output": "iMac Speakers"}, last_restart_at=0.0)
        fake = mock.Mock(echo=echo)
        with mock.patch.object(voice, "current", fake):
            import time
            echo.last_restart_at = time.time() - 2
            ctx = tts.context()
        self.assertEqual(ctx["aec"], "healthy")
        self.assertEqual(ctx["output"], "iMac Speakers")
        self.assertAlmostEqual(ctx["aec_restart_s"], 2, delta=1)


class ReportAndEvents(unittest.TestCase):
    """Asking Jarvis about its voice, and audio-device events landing in the same log."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(tts, "LOG_PATH", self.tmp / "speech.jsonl")
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_echo_helper_events_are_logged(self):
        from jarvis import echo
        echo._log_event("aec_restart", "default mic or speakers changed")
        recs = tts.SpeechLog().recent()
        self.assertEqual(recs[-1]["kind"], "event")
        self.assertEqual(recs[-1]["event"], "aec_restart")

    def test_speech_report_tool_summarizes_cuts_and_events(self):
        from jarvis.tools import hearing
        log = tts.SpeechLog()
        log.write({"kind": "chunk", "text": "Your queen and mine were facing off.", "mode": "render"})
        log.write({"kind": "chunk", "text": "So I'll step over to e4.", "mode": "render", "cut": "dropout",
                   "dropout": {"at_s": 0.8, "silent_s": 0.56}, "load1": 7.2, "output": "iMac Speakers"})
        log.write({"kind": "event", "event": "aec_restart", "detail": "default mic or speakers changed"})
        fn = getattr(hearing.speech_report, "fn", hearing.speech_report)
        out = fn(last=50)
        self.assertIn("2 sentences spoken, 1 cut out", out)
        self.assertIn("went silent for 0.56 s", out)
        self.assertIn("load 7.2", out)
        self.assertIn("aec_restart", out)

    def test_speech_report_with_empty_log(self):
        from jarvis.tools import hearing
        fn = getattr(hearing.speech_report, "fn", hearing.speech_report)
        self.assertIn("No speech logged yet", fn())


if __name__ == "__main__":
    unittest.main()
