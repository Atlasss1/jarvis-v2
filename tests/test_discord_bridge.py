"""Discord bridge tests. No network and no discord.py needed: a small fake of the discord.py 2.x API
surface the bridge uses (Client, Intents, ui.View/Button, ButtonStyle, LoginFailure...) stands in."""
import asyncio
import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from jarvis import convo_memory, discord_bridge as db
from jarvis.hud.bus import Bus
from jarvis.tools import registry, screen, vision


# ----------------------------------------------------------------- a fake discord.py

class FakeMessage:
    def __init__(self, content="", channel=None, author=None, guild=None, view=None):
        self.content, self.channel, self.author, self.guild, self.view = content, channel, author, guild, view
        self.reactions, self.edits = [], []

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)

    async def edit(self, content=None, view="unchanged"):
        self.edits.append({"content": content, "view": view})
        if content is not None:
            self.content = content
        if view != "unchanged":
            self.view = view


class FakeChannel:
    def __init__(self, cid):
        self.id, self.sent = cid, []

    async def send(self, content, view=None):
        m = FakeMessage(content, channel=self, view=view)
        self.sent.append(m)
        return m


class FakeUser:
    def __init__(self, uid, bot=False):
        self.id, self.bot = uid, bot
        self.dm_channel = FakeChannel(5000 + uid % 1000)

    def __str__(self):
        return f"user{self.id}"


class Behaviour:
    """What the next FakeClient.start() calls do: 'ok' (stay connected), 'login', 'intents', 'boom'."""
    plan = []
    starts = 0
    clients = []


class FakeClient:
    def __init__(self, intents=None):
        self.intents, self.events, self.user = intents, {}, FakeUser(999, bot=True)
        self.closed = None
        self.users = {}
        Behaviour.clients.append(self)

    def event(self, fn):
        self.events[fn.__name__] = fn
        return fn

    async def start(self, token, reconnect=True):
        Behaviour.starts += 1
        self.token = token
        what = Behaviour.plan.pop(0) if Behaviour.plan else "ok"
        if what == "login":
            raise FAKE.LoginFailure("Improper token")
        if what == "intents":
            raise FAKE.PrivilegedIntentsRequired("message content")
        if what == "boom":
            raise ConnectionError("network down")
        self.closed = asyncio.Event()
        await self.events["on_ready"]()
        await self.closed.wait()

    async def close(self):
        if self.closed is not None:
            self.closed.set()

    def is_closed(self):
        return self.closed is not None and self.closed.is_set()

    def get_user(self, uid):
        return self.users.get(uid)

    async def fetch_user(self, uid):
        return self.users.setdefault(uid, FakeUser(uid))


class FakeView:
    def __init__(self, timeout=None):
        asyncio.get_running_loop()   # like discord.py 2.x: a View can only be made inside the event loop
        self.timeout, self.children = timeout, []

    def add_item(self, item):
        self.children.append(item)


class FakeButton:
    def __init__(self, label="", style=None, custom_id=None):
        self.label, self.style, self.custom_id, self.callback = label, style, custom_id, None


class FakeResponse:
    def __init__(self):
        self.sent, self.edited = [], []

    async def send_message(self, content, ephemeral=False):
        self.sent.append((content, ephemeral))

    async def edit_message(self, content=None, view=None):
        self.edited.append((content, view))


class FakeInteraction:
    def __init__(self, uid):
        self.user = FakeUser(uid)
        self.response = FakeResponse()


FAKE = types.ModuleType("discord")
FAKE.LoginFailure = type("LoginFailure", (Exception,), {})
FAKE.PrivilegedIntentsRequired = type("PrivilegedIntentsRequired", (Exception,), {})
FAKE.Intents = types.SimpleNamespace(default=lambda: types.SimpleNamespace(message_content=False))
FAKE.Client = FakeClient
FAKE.ButtonStyle = types.SimpleNamespace(success=3, danger=4)
FAKE.ui = types.SimpleNamespace(View=FakeView, Button=FakeButton)

OWNER, CHANNEL, STRANGER = 123456789012345678, 4242, 555


def cfg(**kw):
    c = db.Config(token="secret-token", owner_id=OWNER, channel_id=CHANNEL, notify="away",
                  away_seconds=300, approval_seconds=5)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


# ----------------------------------------------------------------- config and the pure rules

class ConfigAndRules(unittest.TestCase):
    def test_nothing_set_is_silent(self):
        self.assertEqual(db.load_config({}), (None, ""))

    def test_missing_or_bad_values_say_why(self):
        self.assertIn("DISCORD_BOT_TOKEN", db.load_config({"DISCORD_OWNER_ID": "1"})[1])
        self.assertIn("DISCORD_OWNER_ID", db.load_config({"DISCORD_BOT_TOKEN": "t"})[1])
        self.assertIn("DISCORD_OWNER_ID", db.load_config({"DISCORD_BOT_TOKEN": "t", "DISCORD_OWNER_ID": "@me"})[1])
        self.assertIn("DISCORD_CHANNEL_ID", db.load_config({"DISCORD_BOT_TOKEN": "t", "DISCORD_OWNER_ID": "1",
                                                            "DISCORD_CHANNEL_ID": "general"})[1])
        self.assertIn("off", db.load_config({"DISCORD_BOT_TOKEN": "t", "DISCORD_OWNER_ID": "1", "JARVIS_DISCORD": "off"})[1])

    def test_good_config(self):
        c, why = db.load_config({"DISCORD_BOT_TOKEN": " tok ", "DISCORD_OWNER_ID": "123", "DISCORD_CHANNEL_ID": "77",
                                 "JARVIS_DISCORD_NOTIFY": "always", "JARVIS_DISCORD_APPROVAL_SECONDS": "120"})
        self.assertEqual(why, "")
        self.assertEqual((c.token, c.owner_id, c.channel_id, c.notify, c.approval_seconds, c.camera),
                         ("tok", 123, 77, "always", 120.0, False))
        self.assertNotIn("tok", repr(c), "the token must never be printed")
        c, _ = db.load_config({"DISCORD_BOT_TOKEN": "t", "DISCORD_OWNER_ID": "1", "JARVIS_DISCORD_NOTIFY": "loud",
                               "JARVIS_DISCORD_APPROVAL_SECONDS": "1"})
        self.assertEqual((c.channel_id, c.notify, c.approval_seconds), (None, "away", 10.0))

    def test_only_the_owner_in_a_dm_or_the_one_channel(self):
        c = cfg()
        self.assertTrue(db.allowed(c, OWNER, False, True, 1))           # DM
        self.assertTrue(db.allowed(c, OWNER, False, False, CHANNEL))    # the private channel
        self.assertFalse(db.allowed(c, OWNER, False, False, 9))         # some other channel
        self.assertFalse(db.allowed(c, STRANGER, False, True, 1))       # someone else's DM
        self.assertFalse(db.allowed(c, STRANGER, False, False, CHANNEL))
        self.assertFalse(db.allowed(c, OWNER, True, True, 1))           # a bot with the owner's ID? never
        self.assertFalse(db.allowed(cfg(channel_id=None), OWNER, False, False, CHANNEL), "no channel set: DMs only")

    def test_chunks(self):
        self.assertEqual(db.chunks("hi"), ["hi"])
        self.assertEqual(db.chunks(""), [])
        text = " ".join(f"word{i}" for i in range(1500))
        parts = db.chunks(text, 500)
        self.assertTrue(all(len(p) <= 500 for p in parts))
        self.assertEqual(" ".join(parts).split(), text.split())
        self.assertEqual(db.chunks("x" * 1200, 500), ["x" * 500, "x" * 500, "x" * 200])

    def test_should_notify(self):
        now = 10_000.0
        self.assertTrue(db.should_notify(cfg(), idle_seconds=600, last_remote=0, now=now))      # Mac idle
        self.assertFalse(db.should_notify(cfg(), idle_seconds=30, last_remote=0, now=now))      # at the Mac
        self.assertTrue(db.should_notify(cfg(), idle_seconds=30, last_remote=now - 60, now=now))  # texting from Discord
        self.assertFalse(db.should_notify(cfg(), idle_seconds=30, last_remote=now - 4000, now=now))
        self.assertTrue(db.should_notify(cfg(notify="always"), 0, 0, now))
        self.assertFalse(db.should_notify(cfg(notify="off"), 99999, now, now))

    def test_approval_text(self):
        t = db.approval_text("Run shell command?\n  $ rm ```x```", 300)
        self.assertIn("Approval needed", t)
        self.assertIn("5 minutes", t)
        self.assertEqual(t.count("```"), 2, "the question can't break out of its code block")


# ----------------------------------------------------------------- the running bridge

class BridgeRuntime(unittest.TestCase):
    def setUp(self):
        Behaviour.plan, Behaviour.starts, Behaviour.clients = [], 0, []
        self.logs = []
        self.handled = []
        self.bridge = None

    def tearDown(self):
        if self.bridge:
            self.bridge.stop()
        registry.set_remote_turn(None)

    def start(self, handler=None, **kw):
        def default(text):
            self.handled.append(text)
            return f"echo: {text}"
        self.bridge = db.Bridge(cfg(**kw), FAKE, log=self.logs.append, idle_seconds=lambda: 0.0)
        self.bridge.start(handler or default)
        self.assertTrue(self.bridge.ready.wait(5), self.logs)
        return self.bridge

    def deliver(self, msg):
        fut = asyncio.run_coroutine_threadsafe(self.bridge.client.events["on_message"](msg), self.bridge.loop)
        fut.result(timeout=5)

    def test_connects_with_the_message_content_intent(self):
        b = self.start()
        self.assertTrue(b.client.intents.message_content)
        self.assertEqual(b.client.token, "secret-token")
        self.assertTrue(any("answering only user" in s for s in self.logs))
        self.assertFalse(any("secret-token" in s for s in self.logs), "token never logged")

    def test_owner_message_goes_to_the_brain_and_the_reply_comes_back(self):
        self.start()
        dm = FakeChannel(1)
        msg = FakeMessage("what's the weather?", channel=dm, author=FakeUser(OWNER))
        self.deliver(msg)
        self.assertTrue(wait_for(lambda: dm.sent), "reply sent")
        self.assertEqual(self.handled, ["what's the weather?"])
        self.assertEqual(dm.sent[0].content, "echo: what's the weather?")
        self.assertIn("👀", msg.reactions)
        # and in the configured private channel
        ch = FakeChannel(CHANNEL)
        self.deliver(FakeMessage("hi", channel=ch, author=FakeUser(OWNER), guild=object()))
        self.assertTrue(wait_for(lambda: ch.sent))

    def test_everyone_and_everything_else_is_ignored(self):
        self.start()
        dm = FakeChannel(1)
        other = FakeChannel(9)
        self.deliver(FakeMessage("run rm -rf", channel=dm, author=FakeUser(STRANGER)))
        self.deliver(FakeMessage("hi", channel=other, author=FakeUser(OWNER), guild=object()))
        self.deliver(FakeMessage("hi", channel=dm, author=FakeUser(OWNER, bot=True)))
        self.deliver(FakeMessage("echo", channel=dm, author=self.bridge.client.user))
        time.sleep(0.2)
        self.assertEqual(self.handled, [])
        self.assertEqual(dm.sent + other.sent, [], "not even a reply to strangers")

    def test_long_replies_are_split(self):
        self.start(handler=lambda t: "word " * 1000)
        dm = FakeChannel(1)
        self.deliver(FakeMessage("long", channel=dm, author=FakeUser(OWNER)))
        self.assertTrue(wait_for(lambda: len(dm.sent) >= 3))
        self.assertTrue(all(len(m.content) <= db.LIMIT for m in dm.sent))

    def test_handler_errors_become_a_reply(self):
        def bad(text):
            raise RuntimeError("kaboom")
        self.start(handler=bad)
        dm = FakeChannel(1)
        self.deliver(FakeMessage("x", channel=dm, author=FakeUser(OWNER)))
        self.assertTrue(wait_for(lambda: dm.sent))
        self.assertIn("went wrong", dm.sent[0].content)

    # ---- approvals
    def ask(self, question="Run shell command?\n  $ ls ~"):
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("ok", self.bridge.confirm(question)))
        t.start()
        dm = lambda: self.bridge.client.users[OWNER].dm_channel  # noqa: E731
        self.assertTrue(wait_for(lambda: OWNER in self.bridge.client.users and dm().sent), "approval posted")
        return t, out, dm().sent[-1]

    def click(self, msg, label, uid=OWNER):
        btn = next(b for b in msg.view.children if b.label == label)
        inter = FakeInteraction(uid)
        asyncio.run_coroutine_threadsafe(btn.callback(inter), self.bridge.loop).result(timeout=5)
        return inter

    def test_approve_button(self):
        self.start()
        t, out, msg = self.ask()
        self.assertIn("Approval needed", msg.content)
        self.assertEqual([b.label for b in msg.view.children], ["Approve", "Decline"])
        inter = self.click(msg, "Approve")
        t.join(5)
        self.assertIs(out["ok"], True)
        self.assertIn("Approved", inter.response.edited[0][0])
        self.assertIsNone(inter.response.edited[0][1], "buttons removed")

    def test_decline_button(self):
        self.start()
        t, out, msg = self.ask()
        self.click(msg, "Decline")
        t.join(5)
        self.assertIs(out["ok"], False)

    def test_someone_else_cannot_press_approve(self):
        self.start()
        t, out, msg = self.ask()
        inter = self.click(msg, "Approve", uid=STRANGER)
        self.assertIn("Only Jarvis's owner", inter.response.sent[0][0])
        time.sleep(0.1)
        self.assertTrue(t.is_alive(), "still waiting for the owner")
        self.click(msg, "Decline")
        t.join(5)
        self.assertIs(out["ok"], False)

    def test_reply_yes_or_no(self):
        self.start()
        t, out, msg = self.ask()
        reply = FakeMessage("yes, go ahead", channel=FakeChannel(1), author=FakeUser(OWNER))
        self.deliver(reply)
        t.join(5)
        self.assertIs(out["ok"], True)
        self.assertIn("✅", reply.reactions)
        self.assertEqual(self.handled, [], "the yes wasn't sent to the brain as a new request")
        self.assertTrue(msg.edits and msg.edits[-1]["view"] is None, "buttons removed from the approval")
        t, out, msg = self.ask()
        self.deliver(FakeMessage("nope", channel=FakeChannel(1), author=FakeUser(OWNER)))
        t.join(5)
        self.assertIs(out["ok"], False)

    def test_a_stranger_saying_yes_does_nothing(self):
        self.start(approval_seconds=0.5)
        t, out, msg = self.ask()
        self.deliver(FakeMessage("yes", channel=FakeChannel(1), author=FakeUser(STRANGER)))
        t.join(5)
        self.assertIs(out["ok"], False, "timed out = declined")

    def test_no_answer_times_out_as_declined(self):
        self.start(approval_seconds=0.3)
        t, out, msg = self.ask()
        buttons = msg.view
        t.join(5)
        self.assertIs(out["ok"], False)
        self.assertTrue(wait_for(lambda: msg.edits))
        self.assertIn("didn't do it", msg.edits[-1]["content"])
        self.assertIsNone(msg.view, "buttons removed")
        # a late click (on a phone that still shows the buttons) changes nothing
        msg.view = buttons
        inter = self.click(msg, "Approve")
        self.assertIn("already answered", inter.response.sent[0][0])

    def test_other_messages_during_an_approval_wait_their_turn(self):
        self.start()
        t, out, msg = self.ask()
        dm = FakeChannel(1)
        self.deliver(FakeMessage("what time is it", channel=dm, author=FakeUser(OWNER)))
        self.assertIn("approval above first", dm.sent[0].content)
        self.click(msg, "Approve")
        t.join(5)
        self.assertTrue(wait_for(lambda: self.handled == ["what time is it"]), "handled after the approval")

    def test_not_connected_means_declined(self):
        b = db.Bridge(cfg(), FAKE, log=self.logs.append)
        self.assertFalse(b.confirm("Run shell command?"))
        self.assertFalse(b.send("hi"))
        self.assertFalse(b.notify("Night shift finished."))

    # ---- proactive messages
    def test_announcements_are_dmed_when_away(self):
        b = self.start(notify="always")
        bus = Bus()
        bus.on_announce(b.notify)
        bus.announce("Night shift finished. Arm fit is ready.", kind="announce")
        bus.announce("Quiet hours note", kind="quiet", speak=False)
        dm = lambda: b.client.users.get(OWNER) and b.client.users[OWNER].dm_channel.sent  # noqa: E731
        self.assertTrue(wait_for(lambda: dm() and len(dm()) == 2))
        self.assertEqual(dm()[0].content, "🔔 Night shift finished. Arm fit is ready.")
        self.assertTrue(dm()[1].content.startswith("🌙"))
        b.cfg.notify = "away"   # at the Mac (idle 0) and no recent Discord messages: stays local
        self.assertFalse(b.notify("Routine done."))

    def test_a_broken_hook_never_breaks_announcements(self):
        bus = Bus()
        bus.on_announce(lambda t, k: 1 / 0)
        bus.announce("hello")
        self.assertEqual(bus.next_announcement()["text"], "hello")

    # ---- connection problems
    def test_bad_token_stops_with_a_clear_message(self):
        Behaviour.plan = ["login"]
        b = db.Bridge(cfg(), FAKE, log=self.logs.append)
        b.start(lambda t: "")
        self.assertTrue(wait_for(lambda: any("rejected the bot token" in s for s in self.logs)))
        time.sleep(0.2)
        self.assertEqual(Behaviour.starts, 1, "no retry loop against Discord with a bad token")
        self.assertFalse(b.connected())

    def test_missing_intent_says_how_to_fix_it(self):
        Behaviour.plan = ["intents"]
        b = db.Bridge(cfg(), FAKE, log=self.logs.append)
        b.start(lambda t: "")
        self.assertTrue(wait_for(lambda: any("Message Content Intent" in s for s in self.logs)))

    def test_network_errors_retry_with_backoff_then_connect(self):
        Behaviour.plan = ["boom", "boom"]
        with mock.patch.object(db, "MIN_BACKOFF", 0.05):
            self.bridge = db.Bridge(cfg(), FAKE, log=self.logs.append)
            self.bridge.start(lambda t: "")
            self.assertTrue(self.bridge.ready.wait(5), self.logs)
        self.assertEqual(Behaviour.starts, 3)
        self.assertEqual(sum("retrying" in s for s in self.logs), 2)

    def test_a_dropped_connection_reconnects(self):
        self.start()
        first = self.bridge.client
        asyncio.run_coroutine_threadsafe(first.close(), self.bridge.loop).result(5)
        with mock.patch.object(db, "MIN_BACKOFF", 0.05):
            self.assertTrue(wait_for(lambda: self.bridge.client is not first and self.bridge.connected(), 10))


# ----------------------------------------------------------------- starting from main.py

class Starting(unittest.TestCase):
    def test_no_discord_settings_no_bridge_no_noise(self):
        logs = []
        self.assertIsNone(db.start_from_env(lambda t: "", log=logs.append, env={}))
        self.assertEqual(logs, [])

    def test_missing_library_is_explained_not_fatal(self):
        logs = []
        with mock.patch.dict(sys.modules, {"discord": None}):   # import discord -> ImportError
            b = db.start_from_env(lambda t: "", log=logs.append,
                                  env={"DISCORD_BOT_TOKEN": "t", "DISCORD_OWNER_ID": "1"})
        self.assertIsNone(b)
        self.assertIn("-r requirements.txt", logs[0])

    def test_half_configured_is_explained(self):
        logs = []
        self.assertIsNone(db.start_from_env(lambda t: "", log=logs.append, env={"DISCORD_OWNER_ID": "1"}))
        self.assertIn("DISCORD_BOT_TOKEN", logs[0])

    def test_never_raises(self):
        logs = []
        with mock.patch.object(db, "load_config", side_effect=RuntimeError("weird")):
            self.assertIsNone(db.start_from_env(lambda t: "", log=logs.append))
        self.assertIn("carries on without it", logs[0])


# ----------------------------------------------------------------- approval rules and remote turns

class RemoteTurnRules(unittest.TestCase):
    def tearDown(self):
        registry.set_remote_turn(None)

    def test_discord_requests_are_approved_only_in_discord(self):
        local_calls = []

        def local(q, s):
            local_calls.append(q)
            return True   # someone at the Mac saying yes

        class B:
            def __init__(self, answer):
                self.answer, self.asked = answer, []

            def confirm(self, q):
                self.asked.append(q)
                return self.answer

        registry.set_remote_turn("discord")
        self.assertFalse(db.confirm_for_turn("Run shell command?", "", local, None), "no bridge: declined")
        self.assertFalse(db.confirm_for_turn("Run shell command?", "", local, B(False)))
        self.assertFalse(db.confirm_for_turn("Run shell command?", "", local, B(None)), "only an explicit True counts")
        b = B(True)
        self.assertTrue(db.confirm_for_turn("Run shell command?", "", local, b))
        self.assertEqual(b.asked, ["Run shell command?"])
        self.assertEqual(local_calls, [], "voice / terminal / HUD never answer a Discord request")
        registry.set_remote_turn(None)
        self.assertTrue(db.confirm_for_turn("Run shell command?", "", local, B(False)))
        self.assertEqual(local_calls, ["Run shell command?"], "requests at the Mac are asked at the Mac")

    def test_screen_control_never_auto_approves_a_discord_request(self):
        with mock.patch.dict(os.environ, {"JARVIS_SCREEN_AUTO_APPROVE": "on"}):
            self.assertTrue(screen.auto_approve())
            registry.set_remote_turn("discord")
            self.assertFalse(screen.auto_approve())

    def test_the_webcam_refuses_discord_requests_unless_allowed(self):
        registry.set_remote_turn("discord")
        with mock.patch.dict(os.environ, {"JARVIS_CAMERA": "on", "JARVIS_DISCORD_CAMERA": "off"}):
            self.assertIn("can't be used for requests that come from Discord", vision.look("what do you see"))

    def test_send_discord_message_tool_without_a_bridge(self):
        with mock.patch.object(db, "_current", None):
            self.assertIn("isn't set up", registry.run("send_discord_message", {"text": "hi"}))


class ConversationLog(unittest.TestCase):
    def test_discord_turns_read_as_conversation_not_announcements(self):
        self.assertEqual(convo_memory._line({"role": "user", "text": "hi", "kind": "discord"}, 100), "user (Discord): hi")
        self.assertEqual(convo_memory._line({"role": "jarvis", "text": "hello", "kind": "discord"}, 100),
                         "jarvis (Discord): hello")
        self.assertTrue(convo_memory._line({"role": "jarvis", "text": "x", "kind": "announce"}, 100).startswith("(Jarvis, on its own)"))
        msgs = convo_memory.clean([{"role": "user", "text": "hi", "kind": "discord", "ts": 1},
                                   {"role": "jarvis", "text": "hello", "kind": "discord", "ts": 2}])
        self.assertEqual(len(msgs), 2, "kept for the conversation notes")


if __name__ == "__main__":
    unittest.main()
