"""Webcam (look tool) checks that don't need a real camera or network.

Run:  python -m unittest discover -s tests -t .
"""
import base64
import os
import unittest
from unittest import mock

from jarvis.tools import registry, vision


class VisionTest(unittest.TestCase):
    def setUp(self):
        vision._recent.clear()

    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_CAMERA", None)
            self.assertFalse(vision.enabled())
            out = registry.run("look", {"request": "take a look"})
            self.assertIn("turned off", out)

    def test_never_picks_screen_and_prefers_builtin(self):
        devices = [(0, "Capture screen 0"), (1, "iPhone Camera"), (2, "FaceTime HD Camera")]
        self.assertEqual(vision.pick_camera(devices), (2, "FaceTime HD Camera"))
        self.assertEqual(vision.pick_camera(devices[:2]), (1, "iPhone Camera"))
        with self.assertRaises(RuntimeError):
            vision.pick_camera([(0, "Capture screen 0")])
        self.assertEqual(vision.pick_camera(devices, "iphone")[0], 1)

    def test_rate_limit(self):
        self.assertTrue(all(vision._rate_ok() for _ in range(vision.MAX_PER_MINUTE)))
        self.assertFalse(vision._rate_ok())

    def test_image_reaches_claude_as_image_block(self):
        fake = b"\xff\xd8fakejpeg"
        with mock.patch.dict(os.environ, {"JARVIS_CAMERA": "on", "JARVIS_CAMERA_SAVE": "off"}), \
                mock.patch.object(vision, "capture", return_value=(fake, "FaceTime HD Camera")), \
                mock.patch.object(vision.subprocess, "Popen"):
            blocks = registry.run_content("look", {"request": "what do you see"})
        self.assertEqual(blocks[0]["type"], "text")
        self.assertEqual(blocks[1], {"type": "image", "mimeType": "image/jpeg",
                                     "data": base64.b64encode(fake).decode()})

    def test_not_available_to_automations(self):
        from jarvis.auto import llm
        self.assertNotIn("look", llm.SAFE_TOOLS)

    def test_system_prompt_formats(self):
        from jarvis import brain
        for camera in ("", brain.CAMERA):
            for screen in ("", brain.SCREEN):
                for quiet in ("", brain.QUIET):
                    text = brain.SYSTEM.format(facts="(none)", camera=camera, screen=screen, quiet=quiet)
                    self.assertNotIn("{", text.replace("{}", ""))


if __name__ == "__main__":
    unittest.main()
