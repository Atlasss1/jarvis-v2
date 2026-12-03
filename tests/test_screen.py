import os
os.environ.setdefault("JARVIS_SCREEN_AUTO_APPROVE", "off")  # these tests cover the batch approval path
"""Screen control checks. They use a fake helper, so nothing really clicks, types or takes a screenshot.

Run:  python -m unittest discover -s tests -t .
"""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis.auto import llm
from jarvis.hud.bus import bus
from jarvis.tools import registry, screen

SHOT = {"width": 1280, "height": 800, "sx": 1440 / 1280, "sy": 900 / 800, "taken": 0}


class FakeProc:
    def __init__(self):
        self.stdin = io.StringIO()

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class FakeHelper:
    """Stands in for the Swift helper: remembers what it was asked to do and plays back a fake desktop."""

    def __init__(self):
        self.front = {"name": "Safari", "bundle": "com.apple.Safari", "pid": 100, "window": "Job application"}
        self.cursor = [500.0, 400.0]
        self.perms = {"accessibility": True, "screen_recording": True}
        self.elements = {}              # (x, y) -> chain; default is a text field owned by Safari
        self.focused = [{"role": "AXTextField", "description": "First name", "pid": 100, "editable": True}]
        self.calls = []
        self.typed = []
        self.on_action = None           # callback(helper, call) after each action, to simulate the user
        self.home = dict(self.front)
        self.activated = []

    def call(self, *args, stdin=None, timeout=20):
        cmd, rest = args[0], args[1:]
        if cmd in ("status", "request"):
            return {"ok": True, **self.perms, "frontmost": dict(self.front),
                    "display": {"width": 1440, "height": 900, "scale": 2, "count": 1},
                    "cursor": {"x": self.cursor[0], "y": self.cursor[1]}}
        if cmd == "element":
            key = (round(rest[0]), round(rest[1]))
            return {"ok": True, "chain": self.elements.get(key, [{"role": "AXTextField", "pid": 100}])}
        if cmd == "focused":
            return {"ok": True, "chain": self.focused}
        if cmd == "activate":
            self.activated.append(rest)
            if rest[0] == self.home["pid"]:
                self.front = dict(self.home)
            return {"ok": True, "frontmost": dict(self.front)}
        self.calls.append(args)
        if cmd in ("move", "click", "scroll"):
            self.cursor = [float(rest[0]), float(rest[1])]
        if cmd == "type":
            self.typed.append(stdin)
        if self.on_action:
            self.on_action(self, args)
        return {"ok": True}

    def overlay(self, text):
        return FakeProc()


class ScreenTestCase(unittest.TestCase):
    def setUp(self):
        self.helper = FakeHelper()
        self.tmp = tempfile.TemporaryDirectory()
        self.answers = []          # what the fake user says to each approval, in order (default: yes)
        self.questions = []

        def fake_confirm(question, spoken=""):
            self.questions.append(question)
            return self.answers.pop(0) if self.answers else True

        def fake_capture(status=None):
            screen._state.turn.shot = dict(SHOT, taken=__import__("time").time())
            return b"\xff\xd8jpeg", screen._state.turn.shot

        self.patches = [
            mock.patch.object(screen, "helper", self.helper),
            mock.patch.object(screen, "AUDIT_LOG", Path(self.tmp.name) / "audit.log"),
            mock.patch.object(screen, "capture", side_effect=fake_capture),
            mock.patch.object(screen, "STEP_PAUSE", 0),
            mock.patch.object(screen.time, "sleep", lambda s: None),
            mock.patch.dict(os.environ, {"JARVIS_SCREEN_CONTROL": "on"}),
        ]
        for p in self.patches:
            p.start()
        registry.set_confirm(fake_confirm)
        screen.set_enabled(None)
        screen.begin_turn()
        screen._state.shots.clear()
        bus.clear_screen_stop()
        bus.approval = None

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        registry.set_confirm(lambda q, s="": False)
        screen.set_enabled(None)
        self.tmp.cleanup()

    def look(self):
        return registry.run_content("see_screen", {"request": "fill out this form"})

    def act(self, actions, app="Safari", goal="Fill in the name"):
        return registry.run_content("screen_actions", {"app": app, "goal": goal, "actions": actions})

    @staticmethod
    def text(blocks):
        return " ".join(b.get("text", "") for b in blocks if b["type"] == "text")


class OnOffTest(ScreenTestCase):
    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_SCREEN_CONTROL", None)
            self.assertFalse(screen.enabled())
            self.assertIn("turned off", registry.run("see_screen", {"request": "look"}))
            self.assertIn("turned off", self.text(self.act([{"do": "wait", "target": "x", "seconds": 1}])))
        self.assertEqual(self.helper.calls, [])

    def test_voice_toggle_needs_approval_to_turn_on(self):
        with mock.patch.dict(os.environ, {"JARVIS_SCREEN_CONTROL": "off"}):
            self.answers = [False]
            self.assertIn("decided not", registry.run("screen_control", {"action": "on"}))
            self.assertFalse(screen.enabled())
            self.answers = [True]
            self.assertIn("is on", registry.run("screen_control", {"action": "on"}))
            self.assertTrue(screen.enabled())
            registry.run("screen_control", {"action": "off"})
            self.assertFalse(screen.enabled())

    def test_not_available_to_night_shift_or_routines(self):
        for name in ("see_screen", "screen_actions", "screen_control"):
            self.assertNotIn(name, llm.SAFE_TOOLS)

    def test_see_screen_sends_an_image(self):
        blocks = self.look()
        self.assertEqual(blocks[-1]["type"], "image")
        self.assertIn("1280x800", self.text(blocks))
        self.assertIn("Safari", self.text(blocks))

    def test_see_screen_needs_a_request(self):
        self.assertIn("asks you", registry.run("see_screen", {"request": "  "}))


class AppScopeTest(unittest.TestCase):
    def test_terminals_password_managers_and_settings_are_denied(self):
        for name, bundle in [("Terminal", "com.apple.Terminal"), ("iTerm2", "com.googlecode.iterm2"),
                             ("Warp", "dev.warp.Warp-Stable"), ("System Settings", "com.apple.systempreferences"),
                             ("1Password 8", "com.1password.1password"), ("Keychain Access", ""),
                             ("Passwords", "com.apple.Passwords"), ("Script Editor", "com.apple.ScriptEditor2")]:
            self.assertTrue(screen.denied_reason(name, bundle), name)

    def test_browsers_and_normal_apps_are_allowed(self):
        for name in ("Safari", "Google Chrome", "Firefox", "Notes", "CapCut", "Godot"):
            self.assertEqual(screen.denied_reason(name), "", name)

    def test_allowlist_narrows(self):
        with mock.patch.dict(os.environ, {"JARVIS_SCREEN_APPS": "Safari, CapCut"}):
            self.assertEqual(screen.denied_reason("Safari"), "")
            self.assertIn("JARVIS_SCREEN_APPS", screen.denied_reason("Google Chrome"))
            # the deny list still wins over the allowlist
        with mock.patch.dict(os.environ, {"JARVIS_SCREEN_APPS": "Terminal"}):
            self.assertIn("off limits", screen.denied_reason("Terminal"))


class SensitiveTextTest(unittest.TestCase):
    def test_card_numbers(self):
        self.assertTrue(screen.looks_like_card("4242 4242 4242 4242"))
        self.assertTrue(screen.looks_like_card("card: 4111-1111-1111-1111 thanks"))
        self.assertFalse(screen.looks_like_card("4242 4242 4242 4241"))   # fails the Luhn check
        self.assertFalse(screen.looks_like_card("(970) 555-0134"))
        self.assertFalse(screen.looks_like_card("McKade Mumbower"))

    def test_secrets(self):
        with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "abc123secretvalue"}):
            self.assertTrue(screen.looks_like_secret("here: abc123secretvalue"))
        self.assertTrue(screen.looks_like_secret("sk-ant-api03-abcdefghijklmnopqrstuv"))
        self.assertFalse(screen.looks_like_secret("Cortez, Colorado"))

    def test_field_refusals(self):
        ok = [{"role": "AXTextField", "description": "First name", "editable": True}]
        self.assertEqual(screen.field_refusal(ok, "First name field"), "")
        self.assertIn("password", screen.field_refusal(
            [{"role": "AXTextField", "subrole": "AXSecureTextField", "secure": True}], "Name"))
        for label in ("Card number", "CVV", "Security code", "Routing number", "PIN", "Social Security Number"):
            self.assertTrue(screen.field_refusal([{"role": "AXTextField", "placeholder": label}], "the box"), label)
        self.assertIn("password", screen.field_refusal(ok, "Password field"))
        self.assertIn("not a text field", screen.field_refusal([{"role": "AXButton", "title": "Next"}], "Next"))
        self.assertIn("can't tell", screen.field_refusal([], "Name"))

    def test_submit_like_clicks(self):
        button = [{"role": "AXStaticText", "value": "Submit application"}, {"role": "AXButton", "title": ""},
                  {"role": "AXGroup", "description": "Apply for this job"}]
        self.assertTrue(screen.risky_click(button, "the blue button"))
        # a heading *around* a harmless button doesn't count: only up to the button itself
        next_btn = [{"role": "AXButton", "title": "Next"}, {"role": "AXGroup", "description": "Apply for this job"}]
        self.assertEqual(screen.risky_click(next_btn, "Next button"), "")
        self.assertTrue(screen.risky_click([{"role": "AXTextField"}], "Send message button"))
        for word in ("Buy now", "Place order", "Pay $20", "Send", "Post", "Delete", "Confirm", "Apply"):
            self.assertTrue(screen.risky_click([{"role": "AXButton", "title": word}], "button"), word)
        for word in ("Next", "Back", "Upload resume", "Continue", "First name"):
            self.assertEqual(screen.risky_click([{"role": "AXButton", "title": word}], "button"), "", word)


class KeysTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(screen.parse_keys("cmd+a")[:2], (0, 0x100000))
        self.assertEqual(screen.parse_keys("Shift + Tab")[:2], (48, 0x20000))
        self.assertEqual(screen.parse_keys("esc")[0], 53)
        self.assertEqual(screen.parse_keys("return")[0], 36)

    def test_blocked_and_unknown(self):
        for combo in ("cmd+tab", "cmd+space", "ctrl+space", "cmd+option+esc", "cmd+shift+q", "ctrl+cmd+q",
                      "command+tab", "alt+cmd+escape"):
            with self.assertRaises(screen.ScreenError, msg=combo):
                screen.parse_keys(combo)
        with self.assertRaises(screen.ScreenError):
            screen.parse_keys("cmd+banana")
        with self.assertRaises(screen.ScreenError):
            screen.parse_keys("hyper+a")

    def test_return_may_submit(self):
        _, _, combo, key = screen.parse_keys("return")
        self.assertTrue(screen.key_may_submit(key, combo, [{"role": "AXTextField", "description": "Email"}]))
        self.assertTrue(screen.key_may_submit(key, combo, [{"role": "AXTextArea"}]))  # chat boxes send on Return
        self.assertEqual(screen.key_may_submit(key, combo, [{"role": "AXTextField", "subrole": "AXSearchField"}]), "")
        _, _, combo, key = screen.parse_keys("space")
        self.assertTrue(screen.key_may_submit(key, combo, [{"role": "AXButton", "title": "Send"}]))
        self.assertEqual(screen.key_may_submit(key, combo, [{"role": "AXTextField"}]), "")
        _, _, combo, key = screen.parse_keys("tab")
        self.assertEqual(screen.key_may_submit(key, combo, [{"role": "AXTextField"}]), "")


class ValidateTest(unittest.TestCase):
    def test_needs_a_screenshot_first(self):
        with self.assertRaisesRegex(screen.ScreenError, "see_screen"):
            screen.validate([{"do": "key", "keys": "tab", "target": "next field"}], None)

    def test_rejects_bad_batches(self):
        bad = [
            [{"do": "click", "target": "x", "x": 5000, "y": 10}],              # off the screenshot
            [{"do": "click", "target": "x"}],                                  # no coordinates
            [{"do": "type", "target": "Name", "text": "a\nb"}],                # Return hidden in text
            [{"do": "type", "target": "Password", "text": "hunter22"}],        # password field
            [{"do": "type", "target": "Notes", "text": "4242424242424242"}],   # card number
            [{"do": "type", "target": "Name", "text": "x" * 501}],
            [{"do": "fly", "target": "x"}],
            [{"do": "wait", "target": "", "seconds": 1}],
            [{"do": "scroll", "target": "page", "x": 1, "y": 1, "amount": 0}],
            [{"do": "key", "target": "switch", "keys": "cmd+tab"}],
            [{"do": "wait", "target": "x", "seconds": 1}] * (screen.MAX_PER_SEQUENCE + 1),
        ]
        for actions in bad:
            with self.assertRaises(screen.ScreenError, msg=str(actions)[:80]):
                screen.validate(actions, SHOT)

    def test_accepts_a_form_fill(self):
        steps = screen.validate([
            {"do": "click", "target": "First name field", "x": 300, "y": 200},
            {"do": "type", "target": "First name field", "text": "McKade"},
            {"do": "key", "target": "next field", "keys": "tab"},
            {"do": "scroll", "target": "form", "x": 640, "y": 400, "amount": 3},
        ], SHOT)
        self.assertEqual([s.do for s in steps], ["click", "type", "key", "scroll"])
        self.assertEqual(steps[0].point(SHOT), (337.5, 225.0))  # image pixels -> screen points


class FlowTest(ScreenTestCase):
    FORM = [{"do": "click", "target": "First name field", "x": 300, "y": 200},
            {"do": "type", "target": "First name field", "text": "McKade"}]

    def test_must_look_first(self):
        screen._state.turn.shot = None  # no screenshot carried over from an earlier request
        out = self.text(self.act(self.FORM))
        self.assertIn("see_screen", out)
        self.assertEqual(self.helper.calls, [])
        self.assertEqual(self.questions, [])

    def test_happy_path(self):
        self.look()
        blocks = self.act(self.FORM)
        self.assertEqual(blocks[-1]["type"], "image")        # a fresh look comes back for the next step
        self.assertIn("Did 2 of 2", self.text(blocks))
        self.assertEqual(len(self.questions), 1)              # one approval for the whole batch
        self.assertIn('type "McKade" into First name field', self.questions[0])
        self.assertEqual(self.helper.calls[0], ("click", 337.5, 225.0, "left", 1))
        self.assertEqual(self.helper.typed, ["McKade"])
        self.assertEqual(screen._state.turn.actions, 2)
        log = screen.AUDIT_LOG.read_text()
        self.assertIn('"event": "did"', log)
        self.assertNotIn("McKade", log)                       # typed text is logged by length only

    def test_answering_in_terminal_or_hud_doesnt_derail_it(self):
        self.look()
        terminal = {"name": "Terminal", "bundle": "com.apple.Terminal", "pid": 5, "window": "jarvis"}

        def answer_in_terminal(question, spoken=""):
            self.questions.append(question)
            self.helper.front = dict(terminal)    # typing "y" put Terminal in front...
            self.helper.cursor = [50.0, 880.0]    # ...and the mouse moved to get there
            return True
        registry.set_confirm(answer_in_terminal)
        self.helper.elements[(1012, 675)] = [{"role": "AXButton", "title": "Submit", "pid": 100}]
        out = self.text(self.act(self.FORM + [{"do": "click", "target": "Submit", "x": 900, "y": 600}]))
        self.assertIn("Did 3 of 3", out)
        self.assertEqual(self.helper.activated, [(100, "Job application")] * 2)  # after each approval
        self.assertEqual(self.helper.typed, ["McKade"])

    def test_declined_batch_does_nothing(self):
        self.look()
        self.answers = [False]
        self.assertIn("declined", self.text(self.act(self.FORM)))
        self.assertEqual(self.helper.calls, [])

    def test_wrong_app_in_front_is_refused(self):
        self.look()
        self.assertIn("not Google Chrome", self.text(self.act(self.FORM, app="Google Chrome")))
        self.helper.front = {"name": "Terminal", "bundle": "com.apple.Terminal", "pid": 5}
        self.assertIn("off limits", self.text(self.act(self.FORM, app="Terminal")))
        self.assertEqual(self.helper.calls, [])
        self.assertEqual(self.questions, [])

    def test_submit_click_needs_its_own_yes(self):
        self.look()
        self.helper.elements[(1012, 675)] = [{"role": "AXButton", "title": "Submit application", "pid": 100}]
        batch = self.FORM + [{"do": "click", "target": "blue button", "x": 900, "y": 600}]
        self.answers = [True, False]                           # yes to the batch, no to the submit click
        out = self.text(self.act(batch))
        self.assertEqual(len(self.questions), 2)
        self.assertIn("exact step", self.questions[1])
        self.assertIn("Submit application", self.questions[1])
        self.assertIn("Did 2 of 3", out)
        self.assertEqual([c[0] for c in self.helper.calls], ["click", "type"])   # the submit was never clicked
        # and nothing more happens for the rest of this request
        self.assertIn("stopped for this request", self.text(self.act(self.FORM)))
        screen.begin_turn()
        self.assertNotIn("stopped", self.text(self.act(self.FORM)))  # a new request starts fresh (needs a look)

    def test_submit_click_with_yes(self):
        self.look()
        self.helper.elements[(1012, 675)] = [{"role": "AXButton", "title": "Apply", "pid": 100}]
        self.answers = [True, True]
        out = self.text(self.act([{"do": "click", "target": "Apply button", "x": 900, "y": 600}]))
        self.assertIn("Did 1 of 1", out)
        self.assertEqual(self.helper.calls, [("click", 1012.5, 675.0, "left", 1)])

    def test_return_key_needs_its_own_yes(self):
        self.look()
        self.answers = [True, False]
        out = self.text(self.act([{"do": "key", "target": "send the form", "keys": "return"}]))
        self.assertIn("said no", out)
        self.assertEqual(self.helper.calls, [])

    def test_never_types_into_password_fields(self):
        self.look()
        self.helper.focused = [{"role": "AXTextField", "subrole": "AXSecureTextField", "secure": True, "pid": 100}]
        out = self.text(self.act(self.FORM))
        self.assertIn("password", out)
        self.assertEqual(self.helper.typed, [])

    def test_user_moving_the_mouse_stops_it(self):
        self.look()

        def user_grabs_mouse(h, call):
            h.cursor = [10.0, 10.0]
        self.helper.on_action = user_grabs_mouse
        out = self.text(self.act(self.FORM + [{"do": "key", "target": "next", "keys": "tab"}]))
        self.assertIn("moved the mouse", out)
        self.assertEqual(len(self.helper.calls), 1)
        self.assertTrue(screen._state.turn.halted)

    def test_app_switch_mid_batch_stops_it(self):
        self.look()

        def dialog_pops_up(h, call):
            h.front = {"name": "Mail", "bundle": "com.apple.mail", "pid": 7}
        self.helper.on_action = dialog_pops_up
        out = self.text(self.act(self.FORM))
        self.assertIn("Mail came to the front", out)
        self.assertEqual(self.helper.typed, [])

    def test_click_on_another_apps_ui_is_refused(self):
        self.look()
        self.helper.elements[(337, 225)] = [{"role": "AXDockItem", "title": "Terminal", "pid": 42}]
        self.helper.elements[(338, 225)] = self.helper.elements[(337, 225)]
        out = self.text(self.act(self.FORM))
        self.assertIn("another app", out)
        self.assertEqual(self.helper.calls, [])

    def test_hud_stop_button(self):
        self.look()
        bus.request_screen_stop()
        with mock.patch.object(bus, "clear_screen_stop"):  # pressed after the approval
            out = self.text(self.act(self.FORM))
        self.assertIn("Stop", out)
        self.assertEqual(self.helper.calls, [])

    def test_hard_limits(self):
        self.look()
        wait = [{"do": "wait", "target": "page load", "seconds": 0.5}]
        for _ in range(screen.MAX_SEQUENCES):
            self.assertIn("Did 1 of 1", self.text(self.act(wait)))
        self.assertIn("limit", self.text(self.act(wait)))
        self.assertEqual(len(self.questions), screen.MAX_SEQUENCES)

    def test_pending_approval_blocks_actions(self):
        self.look()
        bus.approval = {"id": "x", "question": "Run shell command?"}
        self.assertIn("approval is waiting", self.text(self.act(self.FORM)))
        self.assertEqual(self.helper.calls, [])

    def test_overlay_and_hud_banner(self):
        self.look()
        self.act(self.FORM)
        self.assertIsNotNone(screen.overlay.proc)
        self.assertTrue(bus.screen and bus.screen["active"])
        screen.end_turn()
        self.assertIsNone(screen.overlay.proc)
        self.assertIsNone(bus.screen)


if __name__ == "__main__":
    unittest.main()
