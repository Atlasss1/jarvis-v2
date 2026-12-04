"""Conversation memory: summaries of past conversations survive restarts, stay bounded, and leave
facts and notes alone. No network: the summarizer is faked.

Run:  python -m unittest discover -s tests -t .
"""
import importlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import convo_memory as cm
from jarvis.tools import memory

MIN = 60.0
HOUR = 3600.0
T0 = 1_796_000_000.0  # a fixed "now"-ish timestamp


def msg(role, text, ts, kind=""):
    return {"role": role, "text": text, "ts": ts, "kind": kind}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [mock.patch.object(cm, "DATA", d), mock.patch.object(cm, "LOG", d / "conversation.jsonl"),
                        mock.patch.object(cm, "STORE", d / "conversation_summaries.json"),
                        mock.patch.dict(os.environ, {"JARVIS_CONVO_MEMORY": "on"})]
        for p in self.patches:
            p.start()
        self.calls = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def write_log(self, msgs, extra_lines=()):
        with cm.LOG.open("a") as f:
            for m in msgs:
                f.write(json.dumps(m) + "\n")
            for line in extra_lines:
                f.write(line + "\n")

    def fake(self, text, span):
        self.calls.append((text, span))
        return f"Topics: summary {len(self.calls)}\nDecisions: none\nPending: none"


class SessionTest(Base):
    def test_log_path_matches_the_bus(self):
        busmod = importlib.import_module("jarvis.hud.bus")  # (jarvis.hud.bus the attribute is the Bus object)
        expected = Path(cm.__file__).resolve().parents[1] / "data" / "conversation.jsonl"
        self.assertEqual(Path(busmod.LOG).resolve(), expected)

    def test_split_on_long_gaps(self):
        msgs = [msg("user", "a", T0), msg("jarvis", "b", T0 + 5 * MIN), msg("user", "c", T0 + 2 * HOUR)]
        sessions = cm.split_sessions(msgs)
        self.assertEqual([len(s) for s in sessions], [2, 1])

    def test_clean_drops_overheard_speech(self):
        msgs = [msg("user", "Hi Poppy, how do you want it?", T0),
                msg("jarvis", "(stayed quiet: that didn't sound like it was for me)", T0 + 1, "ignored"),
                msg("user", "What's the weather?", T0 + 2), msg("jarvis", "Sunny.", T0 + 3), msg("user", "  ", T0 + 4)]
        self.assertEqual([m["text"] for m in cm.clean(msgs)], ["What's the weather?", "Sunny."])

    def test_broken_log_lines_are_skipped(self):
        self.write_log([msg("user", "hello", T0)], extra_lines=['{"role": "user", "te', "not json", "[1, 2]"])
        self.assertEqual([m["text"] for m in cm.read_log()], ["hello"])

    def test_transcript_keeps_the_end_when_long(self):
        session = [msg("user", f"message number {i} " + "x" * 300, T0 + i) for i in range(100)]
        text = cm.transcript(session, limit=2000)
        self.assertLessEqual(len(text), 2100)
        self.assertIn("message number 99", text)
        self.assertNotIn("message number 0 ", text)
        self.assertTrue(text.startswith("[…earlier part"))

    def test_announcements_are_marked(self):
        text = cm.transcript([msg("jarvis", "Good morning, forty-two degrees.", T0, "briefing"),
                              msg("user", "thanks", T0 + 1)])
        self.assertIn("(Jarvis, on its own) Good morning", text)
        self.assertIn("user: thanks", text)


class CatchUpTest(Base):
    def test_summarizes_finished_session_once(self):
        self.write_log([msg("user", "Let's build an exoskeleton", T0), msg("jarvis", "Queued for night shift.", T0 + MIN)])
        now = T0 + 2 * HOUR
        self.assertEqual(cm.catch_up(summarizer=self.fake, now=now), 1)
        self.assertIn("user: Let's build an exoskeleton", self.calls[0][0])
        self.assertEqual(cm.catch_up(summarizer=self.fake, now=now), 0)  # nothing new
        state = cm.load()
        self.assertEqual(len(state["summaries"]), 1)
        self.assertEqual(state["summaries"][0]["how"], "claude")
        self.assertEqual(state["through"], T0 + MIN)

    def test_ongoing_session_waits_unless_final(self):
        self.write_log([msg("user", "hi", T0), msg("jarvis", "hello", T0 + 10)])
        self.assertEqual(cm.catch_up(summarizer=self.fake, now=T0 + 5 * MIN), 0)
        self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 5 * MIN), 1)

    def test_new_messages_after_a_summary_make_a_new_session(self):
        self.write_log([msg("user", "first", T0), msg("jarvis", "ok", T0 + 10)])
        cm.catch_up(final=True, summarizer=self.fake, now=T0 + 20)
        # Restarted a minute later and kept talking: only the new part is summarized next time.
        self.write_log([msg("user", "second", T0 + 2 * MIN), msg("jarvis", "sure", T0 + 3 * MIN)])
        cm.catch_up(final=True, summarizer=self.fake, now=T0 + 4 * MIN)
        self.assertNotIn("first", self.calls[1][0])
        self.assertIn("second", self.calls[1][0])

    def test_announcement_only_sessions_are_skipped_but_covered(self):
        self.write_log([msg("jarvis", "Good morning briefing", T0, "briefing")])
        self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(cm.load()["through"], T0)

    def test_fallback_when_claude_fails(self):
        self.write_log([msg("user", "remember the chase wall idea", T0), msg("jarvis", "Will do.", T0 + 5)])

        def broken(text, span):
            raise RuntimeError("offline")
        self.assertEqual(cm.catch_up(final=True, summarizer=broken, now=T0 + 10), 1)
        s = cm.load()["summaries"][0]
        self.assertEqual(s["how"], "fallback")
        self.assertIn("remember the chase wall idea", s["summary"])

    def test_one_failure_skips_claude_for_the_rest_of_the_run(self):
        self.write_log([msg("user", f"talk {i}", T0 + i * 2 * HOUR) for i in range(3)])

        def broken(text, span):
            self.calls.append(text)
            raise TimeoutError("no summary within 90 seconds")
        self.assertEqual(cm.catch_up(final=True, summarizer=broken, now=T0 + 7 * HOUR), 3)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual({s["how"] for s in cm.load()["summaries"]}, {"fallback"})

    def test_fallback_keeps_the_end_of_long_sessions(self):
        session = [msg("user", f"point {i} " + "p" * 100, T0 + i) for i in range(50)]
        rough = cm.fallback_summary(session)
        self.assertLessEqual(len(rough), cm.SUMMARY_CHARS)
        self.assertIn("point 49", rough)

    def test_claude_summarizer_times_out(self):
        import types
        release = threading.Event()
        fake_llm = types.SimpleNamespace(ask=lambda *a, **k: release.wait(5) and "late")
        with mock.patch.dict("sys.modules", {"jarvis.auto.llm": fake_llm}), \
                mock.patch("jarvis.auto.llm", fake_llm, create=True):
            with self.assertRaises(TimeoutError):
                cm.claude_summarizer("user: hi", "Fri Dec 4, 10:00 AM", timeout=0.2)
        release.set()

    def test_claude_summarizer_passes_text_through(self):
        import types
        seen = {}

        def ask(prompt, **kw):
            seen.update(kw, prompt=prompt)
            return "Topics: tiny wins"
        fake_llm = types.SimpleNamespace(ask=ask)
        with mock.patch.dict("sys.modules", {"jarvis.auto.llm": fake_llm}), \
                mock.patch("jarvis.auto.llm", fake_llm, create=True):
            self.assertEqual(cm.claude_summarizer("user: go tiny", "Fri Dec 4, 10:00 AM"), "Topics: tiny wins")
        self.assertIn("user: go tiny", seen["prompt"])
        self.assertIn("Pending:", seen["prompt"])
        self.assertEqual(seen["system"], cm.SUMMARY_SYSTEM)

    def test_background_catch_up_skips_when_busy(self):
        self.write_log([msg("user", "hi", T0)])
        cm._lock.acquire()
        try:
            self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10, wait=False), 0)
        finally:
            cm._lock.release()
        self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10, wait=False), 1)

    def test_empty_summary_counts_as_failure(self):
        self.write_log([msg("user", "hello there", T0)])
        cm.catch_up(final=True, summarizer=lambda t, s: "  ", now=T0 + 10)
        self.assertEqual(cm.load()["summaries"][0]["how"], "fallback")

    def test_bounded_per_run_and_backfill(self):
        # 10 sessions two hours apart; only the newest five get summarized, the rest are marked covered.
        msgs = []
        for i in range(10):
            msgs += [msg("user", f"session {i}", T0 + i * 2 * HOUR), msg("jarvis", "ok", T0 + i * 2 * HOUR + 1)]
        self.write_log(msgs)
        now = T0 + 21 * HOUR
        self.assertEqual(cm.catch_up(summarizer=self.fake, now=now), cm.MAX_SESSIONS_PER_RUN)
        self.assertIn("session 5", self.calls[0][0])
        self.assertEqual(cm.catch_up(summarizer=self.fake, now=now), 0)
        # Nothing older than BACKFILL_HOURS is ever summarized.
        self.write_log([msg("user", "ancient", T0 - 100 * HOUR)])
        self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=now), 0)

    def test_store_is_capped_and_summaries_trimmed(self):
        state = {"version": 1, "through": 0.0,
                 "summaries": [{"start": T0, "end": T0, "messages": 1, "summary": "s", "how": "claude"}] * cm.MAX_KEPT}
        cm._save(state)
        self.write_log([msg("user", "one more", T0 + 10)])
        cm.catch_up(final=True, summarizer=lambda t, s: "y" * 5000, now=T0 + 20)
        saved = cm.load()["summaries"]
        self.assertEqual(len(saved), cm.MAX_KEPT)
        self.assertLessEqual(len(saved[-1]["summary"]), cm.SUMMARY_CHARS)

    def test_corrupt_store_starts_fresh(self):
        cm.STORE.write_text("{not json")
        self.assertEqual(cm.load()["summaries"], [])
        self.write_log([msg("user", "hi", T0)])
        self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10), 1)

    def test_disabled_does_nothing(self):
        self.write_log([msg("user", "hi", T0)])
        with mock.patch.dict(os.environ, {"JARVIS_CONVO_MEMORY": "off"}):
            self.assertEqual(cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10), 0)
            self.assertEqual(cm.prompt_block(now=T0 + 10), "")
            self.assertIsNone(cm.save_on_quit())
        self.assertFalse(cm.STORE.exists())

    def test_concurrent_catch_ups_summarize_once(self):
        self.write_log([msg("user", "hi", T0), msg("jarvis", "hello", T0 + 1)])
        threads = [threading.Thread(target=cm.catch_up, kwargs={"final": True, "summarizer": self.fake, "now": T0 + 10})
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(cm.load()["summaries"]), 1)


class PromptBlockTest(Base):
    def test_empty_when_nothing_happened(self):
        self.assertEqual(cm.prompt_block(now=T0), "")

    def test_loads_latest_summaries_oldest_first(self):
        for i in range(5):
            self.write_log([msg("user", f"talk {i}", T0 + i * 2 * HOUR)])
        cm.catch_up(final=True, summarizer=self.fake, now=T0 + 9 * HOUR)
        block = cm.prompt_block(now=T0 + 9 * HOUR, count=3)
        self.assertIn("summary 3", block)
        self.assertIn("summary 5", block)
        self.assertNotIn("summary 2", block)
        self.assertLess(block.index("summary 3"), block.index("summary 5"))
        self.assertNotIn("word for word", block)  # everything is summarized, so no raw tail

    def test_unsummarized_tail_is_included_word_for_word(self):
        # Jarvis crashed mid-conversation: no summary yet, but the next start still knows what was said.
        self.write_log([msg("user", "I want persistent memory", T0), msg("jarvis", "Queued it.", T0 + 5)])
        block = cm.prompt_block(now=T0 + 60)
        self.assertIn("word for word", block)
        self.assertIn("user: I want persistent memory", block)
        self.assertIn("jarvis: Queued it.", block)

    def test_tail_is_bounded(self):
        self.write_log([msg("user", f"line {i} " + "z" * 1000, T0 + i) for i in range(200)])
        block = cm.prompt_block(now=T0 + 300, count=0)
        self.assertLess(len(block), cm.TAIL_CHARS + 600)
        self.assertIn("line 199", block)
        self.assertNotIn("line 150 ", block)

    def test_whole_block_is_bounded(self):
        state = {"version": 1, "through": T0 + 1000,
                 "summaries": [{"start": T0, "end": T0 + 1, "messages": 1, "summary": "w" * 5000, "how": "claude"}] * 10}
        cm._save(state)
        self.write_log([msg("user", "q" * 2000, T0 + 1001 + i) for i in range(100)])
        block = cm.prompt_block(now=T0 + 2000, count=10)
        self.assertLess(len(block), 10 * (cm.SUMMARY_CHARS + 60) + cm.TAIL_CHARS + 800)

    def test_search(self):
        self.write_log([msg("user", "a", T0), msg("user", "b", T0 + 2 * HOUR)])
        cm.catch_up(final=True, summarizer=lambda t, s: f"Topics: {'exoskeleton' if 'a' in t else 'episode six'}",
                    now=T0 + 3 * HOUR)
        self.assertIn("exoskeleton", cm.search("EXO"))
        self.assertNotIn("episode six", cm.search("exo"))
        self.assertIn("episode six", cm.search(""))
        self.assertEqual(cm.search("lasers"), "No matching conversations.")


class TouchTest(Base):
    def test_long_gap_triggers_background_catch_up(self):
        with mock.patch.object(cm, "catch_up_in_background") as bg:
            cm._last_activity = None
            self.assertFalse(cm.touch(now=T0))
            self.assertFalse(cm.touch(now=T0 + 10 * MIN))
            self.assertTrue(cm.touch(now=T0 + 10 * MIN + cm.GAP_SECONDS))
            bg.assert_called_once_with()

    def test_start_remembers_last_activity_and_catches_up(self):
        self.write_log([msg("user", "hi", T0)])
        with mock.patch.object(cm, "catch_up_in_background") as bg:
            cm.start()
            bg.assert_called_once_with(final=True)
        self.assertEqual(cm._last_activity, T0)


class LeavesOtherMemoryAloneTest(Base):
    def test_facts_and_notes_untouched(self):
        d = Path(self.tmp.name)
        with mock.patch.object(memory, "DATA", d), mock.patch.object(memory, "MEM_FILE", d / "memory.json"):
            memory.remember("Lives in Cortez")
            memory.add_note("ep6 script: might still show up later")
            before = (d / "memory.json").read_text()
            self.write_log([msg("user", "hi", T0)])
            cm.catch_up(final=True, summarizer=self.fake, now=T0 + 10)
            self.assertEqual((d / "memory.json").read_text(), before)
            self.assertIn("Lives in Cortez", memory.facts_block())

    def test_recall_tool_is_registered(self):
        from jarvis import tools
        names = {s["name"] for s in tools.schemas()}
        self.assertIn("recall_conversations", names)
        self.write_log([msg("user", "hi", T0)])
        cm.catch_up(final=True, summarizer=lambda t, s: "Topics: holo viewer", now=T0 + 10)
        self.assertIn("holo viewer", tools.run("recall_conversations", {"search": "holo"}))


class BrainPromptTest(Base):
    def test_system_prompt_includes_recent_conversations(self):
        from jarvis import brain
        self.write_log([msg("user", "make episode six tiny", T0)])
        cm.catch_up(final=True, summarizer=lambda t, s: "Topics: episode six will be tiny", now=T0 + 10)
        b = brain.Brain()
        self.addCleanup(b.loop.close)
        opts = b._options()
        self.assertIn("episode six will be tiny", opts.system_prompt)
        self.assertIn("What you remember about the user", opts.system_prompt)


if __name__ == "__main__":
    unittest.main()
