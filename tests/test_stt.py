"""Speech-to-text vocabulary prompt and transcript fixes (jarvis/stt.py), and how Ears uses them."""
import os
import unittest
from unittest import mock

import numpy as np

from jarvis import stt


class FixTranscript(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"JARVIS_STT_FIXES": "on"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def check(self, heard, expected):
        self.assertEqual(stt.fix_transcript(heard), expected)

    def test_name_misses_at_the_start(self):
        self.check("Hey drivers, what's the weather?", "Hey Jarvis, what's the weather?")
        self.check("Hey, Jonas, what's the weather tomorrow?", "Hey, Jarvis, what's the weather tomorrow?")
        self.check("Okay Travis set a timer", "Okay Jarvis set a timer")
        self.check("Drivers, open Safari.", "Jarvis, open Safari.")
        self.check("Service, what time is it?", "Jarvis, what time is it?")
        self.check("Drabish, play some music.", "Jarvis, play some music.")

    def test_name_miss_at_the_end(self):
        self.check("Thanks, Travis.", "Thanks, Jarvis.")
        self.check("What's next, drivers?", "What's next, Jarvis?")

    def test_real_uses_are_left_alone(self):
        for s in ["My printer drivers stopped working after the update.",
                  "The service at that restaurant was really slow last night.",
                  "Service was slow tonight.",
                  "Travis is coming over later.",
                  "Hey Davis, are you coming?",
                  "Good night to you.",
                  "I'll see three of them tomorrow.",
                  "That's cheap music, honestly."]:
            self.check(s, s)

    def test_names_and_brands(self):
        self.check("Order filament for the bamboo lab printer", "Order filament for the Bambu Lab printer")
        self.check("What does bamboo lavish make?", "What does Bambu Lab make?")
        self.check("Ask Chad GBT about it", "Ask ChatGPT about it")
        self.check("ask chat gpt", "ask ChatGPT")
        self.check("Post the new prompt to play episode", "Post the new Prompt to Play episode")
        self.check("Open the go dot project", "Open the Godot project")
        self.check("Wire the E S P 32", "Wire the ESP32")

    def test_chess(self):
        self.check("Move my night to f3", "Move my knight to f3")
        self.check("night takes e5", "knight takes e5")
        self.check("Knight to sea three", "Knight to c3")
        self.check("pawn to sea 4", "pawn to c4")

    def test_can_be_turned_off(self):
        with mock.patch.dict(os.environ, {"JARVIS_STT_FIXES": "off"}):
            self.check("Hey drivers, what's up?", "Hey drivers, what's up?")


class VocabularyPrompt(unittest.TestCase):
    def test_default_prompt_has_the_words(self):
        with mock.patch.dict(os.environ, {"JARVIS_STT_PROMPT": "on", "JARVIS_STT_VOCAB": ""}), \
                mock.patch.object(stt, "VOCAB_FILE", stt.DATA / "does-not-exist.txt"):
            p = stt.build_prompt()
        for w in ["Jarvis", "Bambu Lab", "ESP32", "Prompt to Play", "Godot", "Veronica", "Hershey", "Knight to c3"]:
            self.assertIn(w, p)

    def test_extra_words_from_env_and_file(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "stt_vocab.txt"
            f.write_text("# my words\nOctavius\njarvis\n")
            with mock.patch.dict(os.environ, {"JARVIS_STT_VOCAB": "Common Plate, MyoWare"}), \
                    mock.patch.object(stt, "VOCAB_FILE", f):
                words = stt.vocab_words()
        self.assertIn("Common Plate", words)
        self.assertIn("MyoWare", words)
        self.assertIn("Octavius", words)
        self.assertEqual(sum(w.lower() == "jarvis" for w in words), 1)  # no duplicates
        self.assertNotIn("# my words", words)

    def test_off(self):
        with mock.patch.dict(os.environ, {"JARVIS_STT_PROMPT": "off"}):
            self.assertIsNone(stt.build_prompt())

    def test_long_prompts_are_trimmed_from_the_front(self):
        p = stt.build_prompt([f"word{i}" for i in range(300)])
        self.assertLessEqual(len(p), stt.MAX_PROMPT_CHARS)
        self.assertTrue(p.endswith(stt.CHESS))


class EarsTranscribe(unittest.TestCase):
    def make_ears(self, model):
        from jarvis.voice import Ears
        ears = Ears.__new__(Ears)  # skip loading a real model
        ears.model, ears.backend, ears.beam, ears.prompt = model, "faster-whisper", 5, "Jarvis, Godot."
        return ears

    def test_passes_prompt_and_beam_and_fixes_text(self):
        seg = mock.Mock(text=" Hey drivers, open the go dot project. ")
        model = mock.Mock()
        model.transcribe.return_value = ([seg], None)
        ears = self.make_ears(model)
        with mock.patch.dict(os.environ, {"JARVIS_STT_FIXES": "on"}):
            out = ears.transcribe(np.zeros(16000, dtype=np.float32))
        self.assertEqual(out, "Hey Jarvis, open the Godot project.")
        kw = model.transcribe.call_args.kwargs
        self.assertEqual(kw["initial_prompt"], "Jarvis, Godot.")
        self.assertEqual(kw["beam_size"], 5)
        self.assertTrue(kw["vad_filter"])

    def test_too_short_is_empty(self):
        model = mock.Mock()
        self.assertEqual(self.make_ears(model).transcribe(np.zeros(100, dtype=np.float32)), "")
        model.transcribe.assert_not_called()

    def test_mlx_backend_skips_likely_silence(self):
        from jarvis.voice import Ears
        ears = Ears.__new__(Ears)
        ears.backend, ears.model_name, ears.prompt = "mlx", "mlx-community/whisper-large-v3-turbo", None
        ears._mlx = mock.Mock()
        ears._mlx.transcribe.return_value = {"segments": [
            {"text": " Hey Jarvis.", "no_speech_prob": 0.1}, {"text": " Thank you.", "no_speech_prob": 0.95}]}
        self.assertEqual(ears.transcribe(np.zeros(16000, dtype=np.float32)), "Hey Jarvis.")


if __name__ == "__main__":
    unittest.main()
