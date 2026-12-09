"""Night shift can leave a message that Jarvis DMs to the owner when the shift ends."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from jarvis.auto import nightshift
from jarvis.hud.bus import Bus


class BusOwnerMessageTest(unittest.TestCase):
    def test_no_hook_means_not_sent(self):
        self.assertFalse(Bus().message_owner("hi"))

    def test_hook_receives_text_and_result_is_reported(self):
        b, got = Bus(), []
        b.on_owner_message(lambda t: got.append(t) or True)
        self.assertTrue(b.message_owner("links"))
        self.assertEqual(got, ["links"])

    def test_broken_hook_does_not_raise(self):
        b = Bus()
        b.on_owner_message(lambda t: 1 / 0)
        self.assertFalse(b.message_owner("x"))

    def test_disconnected_hook_returns_false(self):
        b = Bus()
        b.on_owner_message(lambda t: False)  # DiscordBridge.send returns False when not connected
        self.assertFalse(b.message_owner("x"))


class DeliverOwnerMessageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.report = Path(self.dir.name) / "2026-12-07.md"
        self.path = nightshift.owner_message_path(self.report)

    def tearDown(self):
        self.dir.cleanup()

    def test_path_sits_next_to_the_report(self):
        self.assertEqual(self.path.name, "2026-12-07.discord.md")

    def test_no_file_sends_nothing(self):
        with mock.patch.object(nightshift.bus, "message_owner") as m:
            self.assertEqual(nightshift.deliver_owner_message(self.path, time.time()), "")
        m.assert_not_called()

    def test_file_from_an_earlier_run_is_not_resent(self):
        self.path.write_text("old links")
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        with mock.patch.object(nightshift.bus, "message_owner") as m:
            self.assertEqual(nightshift.deliver_owner_message(self.path, time.time()), "")
        m.assert_not_called()

    def test_fresh_file_is_dmed(self):
        start = time.time()
        self.path.write_text("  **Parts** https://example.com  \n")
        with mock.patch.object(nightshift.bus, "message_owner", return_value=True) as m:
            self.assertEqual(nightshift.deliver_owner_message(self.path, start), "sent")
        m.assert_called_once_with("**Parts** https://example.com")

    def test_empty_file_sends_nothing(self):
        start = time.time()
        self.path.write_text("   \n")
        with mock.patch.object(nightshift.bus, "message_owner") as m:
            self.assertEqual(nightshift.deliver_owner_message(self.path, start), "")
        m.assert_not_called()

    def test_without_discord_it_falls_back_to_a_quiet_announcement(self):
        start = time.time()
        self.path.write_text("links")
        with mock.patch.object(nightshift.bus, "message_owner", return_value=False), \
                mock.patch.object(nightshift, "announce") as ann:
            self.assertEqual(nightshift.deliver_owner_message(self.path, start), "fallback")
        ann.assert_called_once()
        self.assertIn("links", ann.call_args[0][0])
        self.assertTrue(ann.call_args.kwargs["quiet"])

    def test_runaway_file_is_capped(self):
        start = time.time()
        self.path.write_text("x" * 50_000)
        with mock.patch.object(nightshift.bus, "message_owner", return_value=True) as m:
            nightshift.deliver_owner_message(self.path, start)
        self.assertEqual(len(m.call_args[0][0]), nightshift.OWNER_MESSAGE_LIMIT)

    def test_system_prompt_explains_the_file(self):
        self.assertIn(".discord.md", nightshift.SYSTEM)


if __name__ == "__main__":
    unittest.main()
