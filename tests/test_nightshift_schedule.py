"""Night shift shouldn't restart every tick for tasks that are only waiting on the user."""
import unittest

from jarvis.auto.scheduler import should_start_for_tasks, task_fingerprint

HOUR = 3600.0


class NightShiftRestartTest(unittest.TestCase):
    def setUp(self):
        self.fp = ["18a9ad"]
        self.now = 1_000_000.0

    def start(self, fp=None, last=None, ended_ago=60.0, idle=68 * 60.0, retry=4):
        return should_start_for_tasks(self.fp if fp is None else fp, self.fp if last is None else last,
                                      self.now - ended_ago, idle, self.now, retry)

    def test_fingerprint_ignores_closed_tasks_and_notes(self):
        tasks = [{"id": "b", "status": "open", "note": "x"}, {"id": "a", "status": "open", "note": "y"},
                 {"id": "c", "status": "done", "note": ""}]
        self.assertEqual(task_fingerprint(tasks), ["a", "b"])

    def test_no_open_tasks_never_starts(self):
        self.assertFalse(should_start_for_tasks([], None, None, 99999, self.now, 4))

    def test_first_run_starts(self):
        self.assertTrue(should_start_for_tasks(self.fp, None, None, 3000, self.now, 4))

    def test_same_tasks_user_still_away_does_not_restart(self):
        # Tonight's bug: run ended 20 s ago, user idle 68 min, same task still open.
        self.assertFalse(self.start(ended_ago=20))

    def test_new_task_restarts(self):
        self.assertTrue(self.start(fp=["18a9ad", "ffff00"]))

    def test_user_came_back_after_last_run_restarts(self):
        # Run ended 2 h ago; user was active 50 min ago (after the run), then left again.
        self.assertTrue(self.start(ended_ago=2 * HOUR, idle=50 * 60))

    def test_retry_after_cooldown(self):
        self.assertFalse(self.start(ended_ago=3.9 * HOUR, idle=5 * HOUR))
        self.assertTrue(self.start(ended_ago=4.1 * HOUR, idle=5 * HOUR))


class ReportAnnouncementTest(unittest.TestCase):
    """A run that dies at once must not re-announce the previous run's report."""

    def test_old_report_is_not_announced(self):
        import os
        import tempfile
        import time
        from pathlib import Path

        from jarvis.auto.nightshift import report_written_since
        with tempfile.TemporaryDirectory() as d:
            report = Path(d) / "2026-11-29.md"
            self.assertFalse(report_written_since(report, time.time()))  # missing file
            report.write_text("# Night shift report: Sunday")
            old = time.time() - 3600
            os.utime(report, (old, old))
            self.assertFalse(report_written_since(report, time.time()))  # written by an earlier run
            report.write_text("# updated")
            self.assertTrue(report_written_since(report, time.time() - 1))  # written by this run

    def test_error_text_from_result(self):
        from types import SimpleNamespace

        from jarvis.auto.nightshift import result_error_text
        msg = SimpleNamespace(subtype="success", api_error_status=429, errors=None,
                              result="Rate limited", terminal_reason=None, stop_reason=None)
        text = result_error_text(msg)
        self.assertIn("429", text)
        self.assertIn("Rate limited", text)
        self.assertEqual(result_error_text(SimpleNamespace(subtype="error_during_execution")),
                         "subtype=error_during_execution")


if __name__ == "__main__":
    unittest.main()
