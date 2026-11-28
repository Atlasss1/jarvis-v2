"""Voice approval and "stay quiet" checks that don't need a microphone or network.

Run:  python -m unittest discover -s tests -t .
"""
import os
import threading
import time
import unittest
from unittest import mock

import numpy as np

from jarvis import approval
from jarvis.hud.bus import Bus


class ParseAnswerTest(unittest.TestCase):
    def test_clear_yes(self):
        for text in ["Yes.", "Yeah. That is dope.", "yep", "Sure, go ahead.", "Go ahead.", "Do it!",
                     "Okay, do it.", "Hey Jarvis, yes.", "Yes please.", "Absolutely.", "You can."]:
            self.assertIs(approval.parse_answer(text), True, text)

    def test_clear_no(self):
        for text in ["No.", "Nope.", "No thanks.", "Not now.", "Don't.", "Cancel that.", "Never mind.",
                     "Wait.", "Nah, leave it."]:
            self.assertIs(approval.parse_answer(text), False, text)

    def test_unclear_is_ignored(self):
        for text in ["", "What? What? What? What?", "Hi, Poppy. Hi, Poppy. How do you want it?",
                     "The dogs have to be there.", "I miss you.", "Nothing.", "It is.", "Oh boy.",
                     "Yeah, no.", "Okay, don't do that.", "Yes, but not now.", "You can't.",
                     "Yes I think that we should probably go to the store",  # a sentence, not an answer
                     "I'm gonna read it.", "Good. Good."]:
            self.assertIsNone(approval.parse_answer(text), text)

    def test_spoken_question_is_first_line_without_code(self):
        q = "Run shell command?\n  $ rm -rf ~/x\n  (clean up)"
        self.assertEqual(approval.spoken_question(q), "Run shell command?")

    def test_enabled_toggle(self):
        with mock.patch.dict(os.environ, {"JARVIS_VOICE_APPROVAL": "off"}):
            self.assertFalse(approval.enabled())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_VOICE_APPROVAL", None)
            self.assertTrue(approval.enabled())


class FakeEars:
    """Plays back a list of transcripts, one per record() call."""

    def __init__(self, heard, delay=0.0):
        self.heard, self.delay, self.calls = list(heard), delay, 0

    def record(self, max_seconds=30, silence_seconds=1.2, start_timeout=None, stop=None):
        self.calls += 1
        time.sleep(self.delay)
        if stop and stop():
            return None
        return np.ones(16000, dtype=np.float32) if self.heard else np.zeros(0, dtype=np.float32)

    def transcribe(self, audio):
        return self.heard.pop(0) if audio.size and self.heard else ""


class ListenTest(unittest.TestCase):
    def setUp(self):
        self.bus = Bus()
        self.aid = self.bus.request_approval("Run shell command?")
        self.said, self.logged = [], []

    def listen(self, ears, seconds=2.0):
        return approval.listen(ears, self.aid, self.bus, time.time() + seconds,
                               say=self.said.append, log=self.logged.append)

    def test_yes_after_background_chatter(self):
        ears = FakeEars(["Hi, Poppy.", "The dogs have to be there.", "Yeah. That is dope."])
        self.assertIs(self.listen(ears), True)
        self.assertIs(self.bus.answer_for(self.aid), True)
        self.assertEqual(self.said, ["Sorry, was that a yes or a no?"])  # asks again only once
        self.assertIn('yes (said: "Yeah. That is dope.")', self.logged)

    def test_no(self):
        self.assertIs(self.listen(FakeEars(["No thanks."])), False)
        self.assertIs(self.bus.answer_for(self.aid), False)

    def test_silence_times_out_without_answering(self):
        self.assertIsNone(self.listen(FakeEars([]), seconds=0.3))
        self.assertIsNone(self.bus.answer_for(self.aid))  # main.confirm decides what a timeout means

    def test_stops_when_answered_elsewhere(self):
        ears = FakeEars(["um"] * 1000, delay=0.05)
        t = threading.Thread(target=self.listen, args=(ears, 5.0))
        t.start()
        time.sleep(0.2)
        self.assertTrue(self.bus.answer(self.aid, False))  # e.g. "n" typed in the terminal
        t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertIs(self.bus.answer_for(self.aid), False)

    def test_spoken_answer_after_terminal_answer_is_ignored(self):
        self.bus.answer(self.aid, False)
        self.assertIsNone(self.listen(FakeEars(["Yes."])))
        self.assertIs(self.bus.answer_for(self.aid), False)


class SpokenPromptTest(unittest.TestCase):
    def test_tools_pass_a_short_spoken_question(self):
        from jarvis.tools import mac, registry
        asked = []
        registry.set_confirm(lambda q, spoken="": asked.append((q, spoken)) or False)
        try:
            out = registry.run("run_shell", {"command": "cd ~/jarvis && git pull", "reason": "merge the webcam branch."})
        finally:
            registry.set_confirm(lambda q, spoken="": False)
        self.assertIn("declined", out)
        self.assertEqual(asked[0][1], "May I run a command? Merge the webcam branch.")
        self.assertIn("git pull", asked[0][0])  # the full command is still shown on screen
        self.assertEqual(mac._ask("run a command", ""), "May I run a command?")


class StayQuietTest(unittest.TestCase):
    def test_is_quiet(self):
        from jarvis.brain import is_quiet
        for reply in ["QUIET", "quiet", "Quiet.", "(quiet)", " QUIET \n"]:
            self.assertTrue(is_quiet(reply), reply)
        for reply in ["", "Quiet night, sir.", "I'll stay quiet unless you need me.", "Done."]:
            self.assertFalse(is_quiet(reply), reply)

    def test_toggle_controls_prompt(self):
        from jarvis import brain
        with mock.patch.dict(os.environ, {"JARVIS_STAY_QUIET": "off"}):
            self.assertFalse(brain.stay_quiet_enabled())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_STAY_QUIET", None)
            self.assertTrue(brain.stay_quiet_enabled())


if __name__ == "__main__":
    unittest.main()
