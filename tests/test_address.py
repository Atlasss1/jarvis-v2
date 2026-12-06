"""Strict addressing (jarvis/address.py): JARVIS_ADDRESS=name only passes phrases that say "Jarvis",
plus follow-ups right after Jarvis speaks. And how the voice loop (main.Input) uses it."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from jarvis import address


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# Phrases the mic really caught on Dec 5 2026 that weren't for Jarvis (Claude had to say QUIET to each).
STRAY = [
    "Oven.", "Yacht.", "My cat can...", "I don't want to cut this.", "Do you get her actual cat food?",
    "Mount riff off.", "It kind of adds me of this husking chicken sauce.", "Kind of like just a creamy tomato sauce. Okay.",
    "Actually I want that.", "The only other way that I can take out.", "It's up, it's up.",
    "But I need to see if they'll fit in my pocket.", "I don't have four nines.", "Can you not come with me?",
    "Yeah.", "I'm finished when he just finished. Okay. Wow.", ". . . . . .", "Why are you guys yelling?",
    "Engage it for...", "Why don't you?", "Knight!", "Mm hoo.",
    # Common words that sound like the name, but not as a first word
    "My printer drivers stopped working.", "The service was slow tonight.", "Travel with Travis next week.",
]
# Real requests from the same day that named Jarvis
ADDRESSED = [
    "Hey Jarvis.", "Okay Jarvis, I just upgraded the plan. Try again.",
    "Okay, Jarvis, go ahead and post the long form video.",
    "Actually Jarvis, is there a way to do that with the camera?", "Jarvis to only listen to me.",
    "What's the weather tomorrow, Jarvis?", "Jarvis's reminders, read them out.",
    # Mishearings Whisper produces for the name
    "Hey drivers, what's the weather?", "Travis, set a timer for ten minutes.", "Jonas what time is it",
    "Service, open Safari.", "OK Jervis, play some music.", "Drabish, what's on my calendar?",
]


class SaysName(unittest.TestCase):
    def test_addressed(self):
        for text in ADDRESSED:
            self.assertTrue(address.says_name(text), text)

    def test_stray(self):
        for text in STRAY:
            self.assertFalse(address.says_name(text), text)

    def test_empty(self):
        self.assertFalse(address.says_name(""))
        self.assertFalse(address.says_name(None))


class Filter(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.a = address.Addressing(mode="name", followup=20, clock=self.clock)

    def test_off_passes_everything(self):
        off = address.Addressing(mode="off", clock=self.clock)
        self.assertFalse(off.enabled)
        for text in STRAY:
            self.assertTrue(off.check(text).allow)

    def test_strays_dropped_with_no_window(self):
        for text in STRAY:
            v = self.a.check(text)
            self.assertFalse(v.allow, text)
            self.assertEqual(v.reason, "no name")

    def test_name_passes(self):
        v = self.a.check("Okay Jarvis, try again.")
        self.assertTrue(v.allow)
        self.assertEqual(v.reason, "name")

    def test_followup_after_jarvis_speaks(self):
        self.a.open_window()  # Jarvis: "Want me to post the pinned comment...?"
        self.clock.t += 8
        v = self.a.check("yeah")
        self.assertTrue(v.allow)
        self.assertEqual(v.reason, "follow-up")
        self.clock.t += 13  # 21 s after Jarvis finished
        self.assertFalse(self.a.check("Oven.").allow)

    def test_name_opens_window_for_a_split_request(self):
        self.assertTrue(self.a.check("Jarvis...").allow)
        self.clock.t += 3
        self.assertTrue(self.a.check("what's the weather tomorrow").allow)

    def test_close_window(self):
        self.a.open_window()
        self.a.close_window()
        self.assertFalse(self.a.check("go ahead").allow)

    def test_zero_followup_means_name_every_time(self):
        a = address.Addressing(mode="name", followup=0, clock=self.clock)
        a.open_window()
        self.assertFalse(a.check("yeah").allow)


class Env(unittest.TestCase):
    def test_default_is_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_ADDRESS", None)
            self.assertEqual(address.mode_from_env(), "off")
            self.assertFalse(address.Addressing().enabled)

    def test_name_and_bad_values(self):
        with mock.patch.dict(os.environ, {"JARVIS_ADDRESS": " Name "}):
            self.assertEqual(address.mode_from_env(), "name")
        with mock.patch.dict(os.environ, {"JARVIS_ADDRESS": "strict-ish"}):
            self.assertEqual(address.mode_from_env(), "off")  # unknown value: safe default

    def test_followup_seconds(self):
        with mock.patch.dict(os.environ, {"JARVIS_FOLLOWUP_SECONDS": "45"}):
            self.assertEqual(address.followup_from_env(), 45.0)
        with mock.patch.dict(os.environ, {"JARVIS_FOLLOWUP_SECONDS": "soon"}):
            self.assertEqual(address.followup_from_env(), address.DEFAULT_FOLLOWUP)
        with mock.patch.dict(os.environ, {"JARVIS_FOLLOWUP_SECONDS": "-5"}):
            self.assertEqual(address.followup_from_env(), 0.0)


class FakeEars:
    def __init__(self, text):
        self.text = text

    def record(self, **kw):
        return np.ones(16000, dtype=np.float32) * 0.01

    def transcribe(self, audio):
        return self.text


class VoiceLoop(unittest.TestCase):
    """main.Input._listen drops unaddressed speech before it reaches Claude."""

    def setUp(self):
        from jarvis import main
        from jarvis.identity import gate
        self.main = main
        self.clock = Clock()
        address.reset_for_tests(address.Addressing(mode="name", followup=20, clock=self.clock))
        self.gate = mock.patch.object(gate, "get", return_value=SimpleNamespace(enabled=False))
        self.gate.start()
        self.msgs = []
        self.bus = [mock.patch.object(main.bus, "message", side_effect=lambda *a, **k: self.msgs.append((a, k))),
                    mock.patch.object(main.bus, "set_state"),
                    mock.patch.object(main, "chime")]
        for p in self.bus:
            p.start()

    def tearDown(self):
        address.reset_for_tests(None)
        self.gate.stop()
        for p in self.bus:
            p.stop()

    def listen(self, text, wake=False):
        inp = self.main.Input(SimpleNamespace(wake=wake), FakeEars(text))
        with mock.patch("builtins.print"):
            return inp._listen() if not wake else None

    def test_drops_stray(self):
        self.assertEqual(self.listen("Do you get her actual cat food?"), "")
        self.assertEqual(self.msgs[-1][1].get("kind"), "ignored")
        self.assertIn("Jarvis", self.msgs[-1][0][1])

    def test_passes_named(self):
        self.assertEqual(self.listen("Hey Jarvis, what's the weather?"), "Hey Jarvis, what's the weather?")
        self.assertEqual(self.msgs, [])

    def test_passes_followup_after_reply(self):
        address.get().open_window()
        self.clock.t += 5
        self.assertEqual(self.listen("Go ahead and do all that."), "Go ahead and do all that.")

    def test_off_by_default_passes_everything(self):
        address.reset_for_tests(address.Addressing(mode="off"))
        self.assertEqual(self.listen("Oven."), "Oven.")


if __name__ == "__main__":
    unittest.main()
