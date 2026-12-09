"""Usage limits and errors: Jarvis pauses until the reset time, says so once, stays quiet for room chatter,
and logs every error. No network: Claude is faked.

Run:  python -m unittest tests.test_limits
"""
import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from claude_agent_sdk import RateLimitEvent, ResultMessage
from claude_agent_sdk.types import RateLimitInfo

from jarvis import brain, convo_memory, limits
from jarvis.auto import llm

# The exact text Claude Code returned on Dec 6 2026, 3:56 to 5:48 PM.
REAL = "You've hit your 5-hour limit · resets 5:50pm (America/Denver) · out of usage credits"

# What the mic heard during that outage (from data/conversation.jsonl). Jarvis said "Something went
# wrong reaching Claude" after every one of these.
HEARD_DEC_6 = [
    "Hello.", "I know.", "I'm a kid. How am I going? How am I going?", "Bye kitty.", "Knight gives a shit.",
    "All right.", "Oh my God, I was with my doctorate.", "Ready, ready, ready, ready, ready.",
    "I don't say anything.", "That's like a Nintendo controller.", "We played it, thanks.", "Yeah, but um.",
    "Knight to.", "No.", "Thank you. Save your life.", "One, two, three.", "It's still four player on the left.",
    "Oh yeah.", "We're all genuinely happy.", "Exactly. Like, what the fuck, man? I bought what? That's my fucking money.",
    "Bad boy.", "That's right.", "Come on, eye to.", "A fucking door.", "I'd rather be a doe, huh?",
    "I got the same life, the road was up.", "We'll do the fuck that.", "Roach, you're not cute.", "I can't go.",
    "Jump back.", "All right.", "Look.", "Your audience chases.", "Thank God.", "You can get ready for it.",
    "Oh, yeah, please.", "Oh no, no, no.", "You're done.",
]


def at(h, m=0, day=6):
    return datetime(2026, 12, day, h, m)


def result(text, is_error=True, status=None, errors=None):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=0, is_error=is_error, num_turns=1,
                         session_id="s", result=text, api_error_status=status, errors=errors)


class Clock:
    """Stands in for time.time() inside limits."""

    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [mock.patch.object(limits, "DATA", d), mock.patch.object(limits, "ERROR_LOG", d / "errors.log")]
        self.clock = Clock(at(15, 56).timestamp())
        self.patches.append(mock.patch.object(limits, "_now", self.clock))
        for p in self.patches:
            p.start()
        limits.clear()

    def tearDown(self):
        limits.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def log(self):
        return limits.ERROR_LOG.read_text() if limits.ERROR_LOG.exists() else ""


class Recognize(unittest.TestCase):
    def test_limit_messages(self):
        for text in [REAL, "Claude AI usage limit reached|1796605800", "API Error: 429 Too Many Requests",
                     "rate_limit_error: Number of requests has exceeded your rate limit",
                     "You've hit your weekly limit · resets Dec 9, 5pm", "You're out of extra usage"]:
            self.assertTrue(limits.is_limit_error(text), text)
        self.assertTrue(limits.is_limit_error("", 429))

    def test_other_errors_are_not_limits(self):
        for text in ["Invalid API key · Please run /login", "Connection error.", "Overloaded",
                     "API Error: 500 Internal server error", "Request timed out"]:
            self.assertFalse(limits.is_limit_error(text), text)
        self.assertFalse(limits.is_limit_error("", 500))

    def test_parse_reset_today(self):
        ts = limits.parse_reset(REAL, now=at(15, 56))
        self.assertEqual(datetime.fromtimestamp(ts), at(17, 50))

    def test_parse_reset_rolls_to_tomorrow(self):
        ts = limits.parse_reset("resets 1am (America/Denver)", now=at(23, 0))
        self.assertEqual(datetime.fromtimestamp(ts), at(1, 0, day=7))

    def test_parse_reset_with_a_date(self):
        ts = limits.parse_reset("You've hit your weekly limit · resets Dec 9, 5pm", now=at(15, 0))
        self.assertEqual(datetime.fromtimestamp(ts), at(17, 0, day=9))
        ts = limits.parse_reset("resets Jan 2 at 9:30am", now=at(15, 0))  # said in December: next year
        self.assertEqual(datetime.fromtimestamp(ts), datetime(2027, 1, 2, 9, 30))

    def test_parse_reset_none(self):
        for text in ["Claude AI usage limit reached", "resets soon", "resets 25pm", ""]:
            self.assertIsNone(limits.parse_reset(text, now=at(12)), text)

    def test_say_time(self):
        now = at(15, 56).timestamp()
        self.assertEqual(limits.say_time(at(17, 50).timestamp(), now), "5:50 PM")
        self.assertEqual(limits.say_time(at(17, 0).timestamp(), now), "5 PM")
        self.assertEqual(limits.say_time(at(1, 0, day=7).timestamp(), now), "tomorrow at 1 AM")
        self.assertEqual(limits.say_time(at(9, 0, day=9).timestamp(), now), "Wednesday at 9 AM")

    def test_addressed(self):
        for text in ["Jarvis, what time is it?", "Hey Jarvis.", "Thanks, Jarvis.", "hey travis what's up",
                     "OK drivers, set a timer", "Is Jarvis working?"]:
            self.assertTrue(limits.addressed(text), text)
        for text in HEARD_DEC_6 + ["My printer drivers stopped working.", "The service was slow."]:
            self.assertFalse(limits.addressed(text), text)


class Pause(Base):
    def test_the_dec_6_outage_replayed(self):
        """38 overheard phrases: one explanation, then silence, and Claude is asked only once."""
        spoken, asked = [], []
        for i, heard in enumerate(HEARD_DEC_6):
            self.clock.t += 60
            if not limits.paused():
                asked.append(heard)
                reply = limits.reply_for(limits.UsageLimit(REAL), heard)
            else:
                reply = limits.reply_for(limits.UsageLimit("paused", limits.paused_until(), fresh=False), heard)
            if reply:
                spoken.append(reply)
        self.assertEqual(asked, ["Hello."])
        self.assertEqual(len(spoken), 1)
        self.assertIn("usage limit", spoken[0])
        self.assertIn("5:50 PM", spoken[0])
        self.assertIn("unless you say my name", spoken[0])

    def test_saying_the_name_gets_an_answer(self):
        limits.on_limit(limits.UsageLimit(REAL), "Hello.")
        self.clock.t += 120
        self.assertIsNone(limits.while_paused("We played it, thanks."))
        self.assertEqual(limits.while_paused("Jarvis, are you there?"), "I'm still out of Claude usage until 5:50 PM.")
        self.clock.t += 5  # an echo or a double "Jarvis?" right away: answered once
        self.assertIsNone(limits.while_paused("Jarvis?"))
        self.clock.t += 30
        self.assertIsNotNone(limits.while_paused("Jarvis?"))

    def test_typed_is_always_answered(self):
        limits.on_limit(limits.UsageLimit(REAL), "hi", typed=True)
        self.assertIsNotNone(limits.while_paused("what's the weather", typed=True))
        self.assertIsNotNone(limits.while_paused("and tomorrow?", typed=True))

    def test_pause_ends_at_the_reset_time(self):
        limits.hit(limits.UsageLimit(REAL))
        self.assertEqual(datetime.fromtimestamp(limits.paused_until()), at(17, 50))
        self.clock.t = at(17, 49).timestamp()
        self.assertTrue(limits.paused())
        self.clock.t = at(17, 50).timestamp()
        self.assertFalse(limits.paused())
        self.assertEqual(limits.status()["paused"], False)

    def test_unreadable_reset_uses_the_fallback(self):
        until = limits.hit(limits.UsageLimit("Claude AI usage limit reached"))
        self.assertAlmostEqual(until - self.clock.t, limits.FALLBACK_PAUSE)

    def test_sdk_reset_time_wins_and_is_bounded(self):
        sdk = at(18, 0).timestamp()
        self.assertEqual(limits.hit(limits.UsageLimit(REAL, sdk)), sdk)
        self.assertEqual(limits.hit(limits.UsageLimit(REAL, self.clock.t - 999)), self.clock.t + 30)
        self.assertEqual(limits.hit(limits.UsageLimit(REAL, self.clock.t + 10**9)), self.clock.t + limits.MAX_PAUSE)

    def test_success_clears(self):
        limits.hit(limits.UsageLimit(REAL))
        limits.succeeded()
        self.assertFalse(limits.paused())

    def test_logged(self):
        limits.hit(limits.UsageLimit(REAL))
        self.assertIn("[usage limit] You've hit your 5-hour limit", self.log())
        self.assertIn("paused until 2026-12-06 17:50", self.log())


class Errors(Base):
    def test_first_error_spoken_then_quiet_unless_addressed(self):
        e = RuntimeError("Connection error.")
        self.assertIn("error log", limits.on_error(e, "Hello."))
        self.clock.t += 30
        self.assertEqual(limits.on_error(e, "Bye kitty."), "")
        self.assertIn("error log", limits.on_error(e, "Jarvis, what's wrong?"))
        self.assertIn("error log", limits.on_error(e, "anything", typed=True))
        self.clock.t += limits.ERROR_QUIET_SECONDS + 1
        self.assertIn("error log", limits.on_error(e, "Oh yeah."))  # long enough: say it again
        log = self.log()
        self.assertEqual(log.count("[error] RuntimeError: Connection error."), 5)
        self.assertIn("heard: Bye kitty.", log)

    def test_log_is_bounded(self):
        with mock.patch.object(limits, "ERROR_LOG_MAX", 2000):
            for i in range(200):
                limits.log_error("error", f"number {i}")
            size = limits.ERROR_LOG.stat().st_size
            self.assertLess(size, 2000 + 200)
            self.assertIn("number 199", self.log())
            self.assertNotIn("number 0\n", self.log())
            self.assertTrue(self.log().startswith("2026") or self.log()[:4].isdigit())

    def test_log_can_be_turned_off(self):
        with mock.patch.dict("os.environ", {"JARVIS_ERROR_LOG": "off"}):
            limits.log_error("error", "x")
        self.assertEqual(self.log(), "")


class FakeClient:
    def __init__(self, *msgs):
        self.msgs, self.sent = msgs, []

    async def query(self, text):
        self.sent.append(text)

    async def receive_response(self):
        for m in self.msgs:
            yield m


class BrainLimits(Base):
    def make(self, *msgs):
        b = brain.Brain()
        b.client = FakeClient(*msgs)
        return b

    def done(self, b):
        b.loop.run_until_complete(b.loop.shutdown_asyncgens())  # the fake stream stopped mid-way
        b.loop.close()

    def test_limit_result_raises_usage_limit(self):
        b = self.make(result(REAL))
        with self.assertRaises(limits.UsageLimit) as cm:
            b.ask("Hello.")
        self.assertTrue(cm.exception.fresh)
        self.assertEqual(cm.exception.message, REAL)
        self.done(b)

    def test_rate_limit_event_reset_time_is_used(self):
        info = RateLimitInfo(status="rejected", resets_at=int(at(17, 50).timestamp()), rate_limit_type="five_hour")
        b = self.make(RateLimitEvent(rate_limit_info=info, uuid="u", session_id="s"), result("API Error"))
        with self.assertRaises(limits.UsageLimit) as cm:
            b.ask("Hello.")
        self.assertEqual(cm.exception.resets_at, int(at(17, 50).timestamp()))
        self.done(b)

    def test_a_warning_event_is_not_a_limit(self):
        info = RateLimitInfo(status="allowed_warning", utilization=0.9)
        b = self.make(RateLimitEvent(rate_limit_info=info, uuid="u", session_id="s"), result("Hi.", is_error=False))
        self.assertEqual(b.ask("Hello."), "Hi.")
        self.done(b)

    def test_429_status_is_a_limit(self):
        b = self.make(result("API Error", status=429))
        with self.assertRaises(limits.UsageLimit):
            b.ask("Hello.")
        self.done(b)

    def test_login_errors_still_raise_not_signed_in(self):
        b = self.make(result("Invalid API key · Please run /login", status=401))
        with self.assertRaises(brain.NotSignedIn):
            b.ask("Hello.")
        self.done(b)

    def test_paused_brain_sends_nothing(self):
        limits.hit(limits.UsageLimit(REAL))
        b = self.make(result("Hi.", is_error=False))
        with mock.patch.object(b, "connect") as connect, self.assertRaises(limits.UsageLimit) as cm:
            b.ask("Hello.")
        self.assertFalse(cm.exception.fresh)
        self.assertEqual(b.client.sent, [])
        connect.assert_not_called()
        self.done(b)

    def test_success_clears_the_pause(self):
        limits.hit(limits.UsageLimit(REAL))
        self.clock.t = at(17, 51).timestamp()
        b = self.make(result("Hi.", is_error=False))
        self.assertEqual(b.ask("Jarvis?"), "Hi.")
        self.assertFalse(limits.paused())
        self.done(b)


class Background(Base):
    def test_llm_ask_skips_while_paused(self):
        limits.hit(limits.UsageLimit(REAL))
        with mock.patch.object(llm, "query") as q, self.assertRaises(limits.UsageLimit):
            llm.ask("brief me")
        q.assert_not_called()

    def test_llm_ask_limit_pauses_everyone(self):
        async def fake_query(prompt, options):
            yield result(REAL)
        with mock.patch.object(llm, "query", fake_query), self.assertRaises(limits.UsageLimit):
            llm.ask("brief me")
        self.assertTrue(limits.paused())

    def test_llm_ask_other_errors_unchanged(self):
        async def fake_query(prompt, options):
            yield result("Overloaded")
        with mock.patch.object(llm, "query", fake_query), self.assertRaises(RuntimeError) as cm:
            llm.ask("brief me")
        self.assertNotIsInstance(cm.exception, limits.UsageLimit)
        self.assertFalse(limits.paused())


class NightShiftWaits(Base):
    """A night shift started while out of usage fails at once and used up the night's only start."""

    def tick(self):
        from jarvis.auto import scheduler
        jobs = mock.MagicMock()
        jobs.check_alerts.return_value, jobs.briefing_due.return_value = [], False
        jobs.gmail_ready.return_value, jobs.due_routines.return_value = False, []
        settings = {"night_shift_enabled": True, "night_window": "23:00-07:00", "away_minutes": 30,
                    "night_retry_hours": 4, "email_watch_enabled": False}
        night = mock.MagicMock(active=False)
        state = {}
        with mock.patch.object(scheduler, "jobs", jobs), mock.patch.object(scheduler, "night", night), \
                mock.patch.object(scheduler.store, "settings", return_value=settings), \
                mock.patch.object(scheduler.store, "state", side_effect=lambda k, d=None: state.get(k, d)), \
                mock.patch.object(scheduler.store, "set_state", side_effect=state.__setitem__), \
                mock.patch.object(scheduler.store, "load", return_value={"night_tasks": []}), \
                mock.patch.object(scheduler.presence, "in_window", return_value=True), \
                mock.patch.object(scheduler.presence, "idle_seconds", return_value=3600):
            scheduler.tick(at(23, 5))
        return night, state

    def test_waits_while_paused(self):
        limits.hit(limits.UsageLimit("resets 1am"))
        night, state = self.tick()
        night.start.assert_not_called()
        self.assertNotIn("night_started_for", state)  # tonight's start isn't used up

    def test_starts_once_the_limit_resets(self):
        night, state = self.tick()
        night.start.assert_called_once()
        self.assertEqual(state["night_started_for"], "2026-12-06")


class Memory(unittest.TestCase):
    def test_quiet_markers_and_their_phrases_are_dropped(self):
        msgs = [
            {"role": "user", "text": "Bye kitty.", "ts": 1, "kind": ""},
            {"role": "jarvis", "text": "(stayed quiet: out of Claude usage until 5:50 PM)", "ts": 2, "kind": "limit"},
            {"role": "user", "text": "Oh yeah.", "ts": 3, "kind": ""},
            {"role": "jarvis", "text": "(stayed quiet: Claude failed again; see data/errors.log)", "ts": 4, "kind": "error"},
            {"role": "user", "text": "Jarvis, weather?", "ts": 5, "kind": ""},
            {"role": "jarvis", "text": "I'm still out of Claude usage until 5:50 PM.", "ts": 6, "kind": ""},
        ]
        self.assertEqual([m["text"] for m in convo_memory.clean(msgs)],
                         ["Jarvis, weather?", "I'm still out of Claude usage until 5:50 PM."])


if __name__ == "__main__":
    unittest.main()
