"""HUD visuals: validation, SVG sanitizing, the image allowlist, sheets, the presenter, the server
route and the browser code (via macOS's JavaScriptCore). No network, microphone or browser needed.

Run:  python -m unittest discover -s tests -t .
"""
import importlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from jarvis.hud import visuals
from jarvis.tools import visuals as vtools

bus_mod = importlib.import_module("jarvis.hud.bus")  # the package re-exports the bus *instance* as `bus`

JSC = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
STATIC = Path(visuals.__file__).parent / "static"


class Captured:
    """Collects what visuals publish, instead of the real bus."""

    def __init__(self):
        self.events = []

    def visual(self, data):
        self.events.append(("visual", data))

    def message(self, role, text, kind=""):
        self.events.append(("message", text))


class BuildTest(unittest.TestCase):
    def test_every_kind(self):
        self.assertEqual(visuals.build("title", "MARK I", "elbow assist")["content"], "elbow assist")
        self.assertEqual(visuals.build("bullets", "S", "one\n\ntwo")["content"], ["one", "two"])
        self.assertEqual(len(visuals.build("bullets", "S", [str(i) for i in range(20)])["content"]), 8)
        self.assertIn("<svg", visuals.build("svg", "x", "visuals/exo/emg_flow.svg")["content"])
        self.assertEqual(visuals.build("mermaid", "x", "graph LR; A-->B")["content"], "graph LR; A-->B")
        chart = visuals.build("chart", "t", json.dumps({"type": "line", "labels": ["a", "b"],
                                                       "series": [{"name": "s", "values": [1, "2"]}], "unit": "Nm"}))
        self.assertEqual(chart["content"]["series"][0]["values"], [1.0, 2.0])
        self.assertEqual(chart["content"]["type"], "line")
        self.assertEqual(visuals.build("image", "", "visuals/exo/elbow_assist.svg")["content"], "/visuals/exo/elbow_assist.svg")

    def test_rejects_bad_input(self):
        for kind, content in [("hologram", "x"), ("bullets", ""), ("mermaid", " "), ("svg", "visuals/exo/nope.svg"),
                              ("svg", "not svg at all"),
                              ("chart", {"labels": ["a", "b"], "series": [{"values": [1]}]}),
                              ("chart", {"labels": [], "series": []})]:
            with self.assertRaises(ValueError, msg=kind):
                visuals.build(kind, "", content)

    def test_duration_is_clamped(self):
        self.assertEqual(visuals.build("title", "t", "", duration=-5)["duration"], 0)
        self.assertEqual(visuals.build("title", "t", "", duration=99999)["duration"], 600)


class SanitizeTest(unittest.TestCase):
    def test_strips_code_and_external_links(self):
        dirty = ('<?xml version="1.0"?><!DOCTYPE svg><svg onload="alert(1)"><script>alert(2)</script>'
                 '<foreignObject><div>x</div></foreignObject><a href="https://evil.example">l</a>'
                 '<image xlink:href="http://evil.example/x.png"/><rect style="fill:url(https://e/x)" onclick=\'x()\'/>'
                 '<use href="#ok"/><rect fill="url(#grad)"/><a href="javascript:alert(3)">j</a></svg>')
        s = visuals.sanitize_svg(dirty)
        for bad in ("onload", "<script", "alert(2)", "foreignObject", "evil.example", "onclick", "javascript", "DOCTYPE", "<?xml"):
            self.assertNotIn(bad, s, bad)
        self.assertIn('href="#ok"', s)
        self.assertIn("url(#grad)", s)

    def test_size_limit(self):
        with self.assertRaises(ValueError):
            visuals.sanitize_svg("<svg>" + "x" * (visuals.MAX_SVG + 1) + "</svg>")

    def test_starter_visuals_survive_sanitizing(self):
        for f in (STATIC / "visuals" / "exo").glob("*.svg"):
            raw = f.read_text()
            clean = visuals.sanitize_svg(raw)
            self.assertGreater(len(clean), 0.9 * len(raw), f.name)  # nothing important stripped
            if "url(#" in raw:
                self.assertIn("url(#", clean)  # arrow markers and gradients kept


class ImageAllowlistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "render.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        (self.tmp / "notes.txt").write_text("hi")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_outside_allowed_dirs_is_refused(self):
        with mock.patch.dict(os.environ, {"JARVIS_VISUAL_DIRS": ""}):
            with self.assertRaises(ValueError):
                visuals.build("image", "", str(self.tmp / "render.png"))

    def test_allowed_dir_registers_an_id(self):
        with mock.patch.dict(os.environ, {"JARVIS_VISUAL_DIRS": str(self.tmp)}):
            url = visuals.build("image", "", str(self.tmp / "render.png"))["content"]
            self.assertTrue(url.startswith("/visual-file/"))
            self.assertEqual(visuals.FILES[url.rsplit("/", 1)[1]], (self.tmp / "render.png").resolve())
            self.assertEqual(visuals.build("image", "", str(self.tmp / "render.png"))["content"], url)  # same id again
            with self.assertRaises(ValueError):
                visuals.build("image", "", str(self.tmp / "notes.txt"))  # not an image
            with self.assertRaises(ValueError):
                visuals.build("image", "", str(self.tmp / "missing.png"))
            with self.assertRaises(ValueError):
                visuals.build("image", "", str(self.tmp / ".." / "etc.png"))  # escapes the folder


class BusTest(unittest.TestCase):
    def test_visual_event_and_snapshot(self):
        b = bus_mod.Bus()
        q = b.subscribe()
        self.assertIsNone(q.get_nowait()["visual"])
        b.visual({"id": "1", "kind": "title"})
        self.assertEqual(q.get_nowait(), {"type": "visual", "visual": {"id": "1", "kind": "title"}})
        self.assertEqual(b.subscribe().get_nowait()["visual"]["id"], "1")  # a tab opened later sees it
        b.visual(None)
        self.assertIsNone(q.get_nowait()["visual"])


class SheetTest(unittest.TestCase):
    def test_exo_explainer_is_valid(self):
        self.assertIn("exo_explainer", visuals.list_sheets())
        sheet = visuals.load_sheet("exo_explainer")
        self.assertEqual(len(sheet["beats"]), 7)
        kinds = [b["visual"]["kind"] for b in sheet["beats"]]
        self.assertEqual(set(kinds), {"title", "svg", "chart", "bullets"})
        spoken = " ".join(b["say"] for b in sheet["beats"])
        self.assertIn("twelve extra pounds", spoken)
        self.assertNotIn("my AI", spoken)

    def test_every_sheet_loads_and_uses_real_files(self):
        sheets = visuals.list_sheets()
        self.assertIn("exo_build_overview", sheets)
        used = set()
        for name in sheets:
            sheet = visuals.load_sheet(name)  # validates every visual
            for b in sheet["beats"]:
                c = (b.get("visual") or {}).get("content")
                if isinstance(c, str) and c.startswith("visuals/"):
                    self.assertTrue((STATIC / c).is_file(), c)
                    used.add(c)
                self.assertNotIn("my AI", b.get("say", ""))
        for f in (STATIC / "visuals" / "exo").iterdir():
            if f.suffix in (".svg", ".png"):
                self.assertIn(f"visuals/exo/{f.name}", used, f"{f.name} isn't used by any sheet")

    def test_build_overview_has_an_image_and_a_wiring_diagram(self):
        sheet = visuals.load_sheet("exo_build_overview")
        kinds = {b["visual"]["kind"] for b in sheet["beats"]}
        self.assertEqual(kinds, {"bullets", "svg", "chart", "image"})
        img = visuals.build(**sheet["beats"][3]["visual"])
        self.assertEqual(img["content"], "/visuals/exo/mark1_render.png")

    def test_episode_2_sheets(self):
        """Night Shift Labs Ep. 2 (the nervous system): five short segments, each under ~45 s,
        always "sir", same numbers as the plan (18 Nm cap, 10% dead band)."""
        names = ["exo_ep02_parts", "exo_ep02_how_emg", "exo_ep02_calibration", "exo_ep02_failsafe", "exo_ep02_outro"]
        for name in names:
            sheet = visuals.load_sheet(name)
            spoken = " ".join(b.get("say", "") for b in sheet["beats"])
            self.assertIn("sir", spoken, name)
            self.assertLess(sum(visuals.beat_seconds(b["say"]) for b in sheet["beats"] if b.get("say")), 45, name)
        cal = visuals.load_sheet("exo_ep02_calibration")
        chart = visuals.build(**cal["beats"][1]["visual"])["content"]
        self.assertEqual(max(chart["series"][0]["values"]), 18)
        self.assertEqual(chart["series"][0]["values"][:2], [0, 0])  # dead band
        for svg in ("emg_signal.svg", "emg_wiring.svg"):
            ET.fromstring((STATIC / "visuals" / "exo" / svg).read_text())  # well-formed XML

    def test_unknown_or_tricky_names(self):
        for name in ("nope", "../../etc/passwd", ""):
            with self.assertRaises(ValueError):
                visuals.load_sheet(name)


class PresentTest(unittest.TestCase):
    def test_visual_comes_up_before_its_line(self):
        cap, said, slept = Captured(), [], []
        speak = lambda text: cap.events.append(("say", text))  # noqa: E731
        with mock.patch.object(visuals, "bus", cap):
            result = visuals.present("exo_explainer", speak=True, speaker=speak, sleep=slept.append)
        kinds = [e[0] for e in cap.events]
        self.assertEqual(kinds[0], "message")
        self.assertEqual(kinds[1:-1], ["visual", "message", "say"] * 7)  # each visual, its subtitle, then the line
        self.assertEqual(cap.events[-1], ("visual", None))  # folds away at the end
        self.assertIn("7 visuals", result)
        self.assertIn("don't repeat", result)

    def test_without_a_voice_beats_are_timed_by_words(self):
        cap, slept = Captured(), []
        with mock.patch.object(visuals, "bus", cap), mock.patch.object(visuals, "_speaker", None):
            visuals.present("exo_explainer", speak=True, sleep=slept.append)
        self.assertNotIn("say", [e[0] for e in cap.events])
        line_waits = slept[1::2][:7]
        self.assertTrue(all(w >= 2.0 for w in line_waits))
        self.assertGreater(sum(slept), 50)  # the explainer is about a minute

    def test_only_one_at_a_time(self):
        with visuals._play_lock:
            self.assertIn("already playing", visuals.present("exo_explainer", speak=False, sleep=lambda s: None))

    def test_stop(self):
        cap = Captured()

        def speak(text):
            cap.events.append(("say", text))
            visuals.stop()

        with mock.patch.object(visuals, "bus", cap):
            result = visuals.present("exo_explainer", speaker=speak, sleep=lambda s: None)
        self.assertEqual([e[0] for e in cap.events].count("say"), 1)
        self.assertIn("stopped early", result)


class MutedVoiceTest(unittest.TestCase):
    def test_a_voice_that_returns_at_once_still_keeps_the_pace(self):
        cap, slept = Captured(), []
        with mock.patch.object(visuals, "bus", cap):
            visuals.present("exo_explainer", speak=True, speaker=lambda t: None, sleep=slept.append)
        self.assertGreater(sum(slept), 50)  # padded to about a minute, not flashed through


class CueTest(unittest.TestCase):
    def test_at_cues_wait_for_their_time(self):
        t = [0.0]
        slept = []

        def sleep(s):
            slept.append(s)
            t[0] += s

        sheet = {"title": "cues", "beats": [
            {"at": 0, "visual": {"kind": "title", "title": "A", "content": ""}},
            {"at": 5.0, "visual": {"kind": "title", "title": "B", "content": ""}},
            {"at": 12.5, "visual": {"kind": "title", "title": "C", "content": ""}}]}
        cap = Captured()
        shown_at = []
        cap.visual = lambda v: shown_at.append((v or {}).get("title") and t[0])
        with mock.patch.object(visuals, "load_sheet", return_value=dict(sheet, name="cues")), \
                mock.patch.object(visuals, "bus", cap):
            visuals.present("cues", speak=False, sleep=sleep, clock=lambda: t[0], lead_in=0.6)
        self.assertEqual(shown_at[:3], [0.0, 5.0, 12.5])

    def test_bad_cue_is_caught_when_loading(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "bad.json").write_text(json.dumps({"beats": [{"at": "soon", "say": "hi"}]}))
            with mock.patch.object(visuals, "SHEETS", tmp):
                with self.assertRaises(ValueError):
                    visuals.load_sheet("bad")
        finally:
            shutil.rmtree(tmp)


class ToolTest(unittest.TestCase):
    def test_tools_answer_in_words(self):
        cap = Captured()
        with mock.patch.object(visuals, "bus", cap):
            self.assertIn("Showing a bullets visual", vtools.show_visual("bullets", "Parts", "MyoWare\nESP32", "", 0))
            self.assertIn("Couldn't show that", vtools.show_visual("hologram", "", "", "", 0))
            self.assertIn("Cleared", vtools.hide_visual())
        self.assertIn("exo_explainer", vtools.present_visuals("list"))
        self.assertIn("Couldn't present", vtools.present_visuals("no_such_sheet"))

    def test_registered_with_the_brain(self):
        from jarvis import tools
        names = {s["name"] for s in tools.schemas()}
        self.assertTrue({"show_visual", "hide_visual", "present_visuals"} <= names)


class _Writer(io.BytesIO):
    def close(self):  # the handler closes its files; keep the bytes readable
        pass


class _Sock:
    """Just enough of a socket to run one HUD request in-process (no port needed)."""

    def __init__(self, raw: bytes):
        self.r, self.w = io.BytesIO(raw), _Writer()

    def makefile(self, mode, *a, **k):
        return self.r if "r" in mode else self.w

    def sendall(self, data):
        self.w.write(data)

    def settimeout(self, t):
        pass

    def setsockopt(self, *a):
        pass


class ServerTest(unittest.TestCase):
    """The HUD's HTTP handler, driven in-process so it runs even where ports can't be opened."""

    @classmethod
    def setUpClass(cls):
        from jarvis.hud import server
        cls.server = server
        cls.token = server.TOKEN

    def get(self, path, host="localhost:8765"):
        sock = _Sock(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        self.server.Handler(sock, ("127.0.0.1", 50000), mock.Mock(server_address=("127.0.0.1", 8765)))
        head, _, body = sock.w.getvalue().partition(b"\r\n\r\n")
        return int(head.split()[1]), body

    def test_bad_host_is_refused(self):
        self.assertEqual(self.get("/visuals.js", host="evil.example")[0], 403)

    def test_static_visual_assets(self):
        self.assertEqual(self.get("/visuals.js")[0], 200)
        status, body = self.get("/visuals/exo/emg_flow.svg")
        self.assertEqual(status, 200)
        self.assertIn(b"<svg", body)
        status, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="stage"', page)
        self.assertIn(b"/visuals.js", page)

    def test_visual_file_needs_token_and_known_id(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "r.png").write_bytes(b"\x89PNGdata")
            with mock.patch.dict(os.environ, {"JARVIS_VISUAL_DIRS": str(tmp)}):
                url = visuals.build("image", "", str(tmp / "r.png"))["content"]
            self.assertEqual(self.get(url)[0], 403)
            self.assertEqual(self.get(url + "?token=wrong")[0], 403)
            self.assertEqual(self.get(url + "?token=" + self.token), (200, b"\x89PNGdata"))
            self.assertEqual(self.get("/visual-file/unknown?token=" + self.token)[0], 404)
        finally:
            shutil.rmtree(tmp)


@unittest.skipUnless(os.path.exists(JSC), "JavaScriptCore shell not found")
class BrowserCodeTest(unittest.TestCase):
    def test_visuals_js_in_javascriptcore(self):
        out = subprocess.run([JSC, str(Path(__file__).parent / "js" / "test_visuals.js"), "--",
                              str(STATIC / "visuals.js"), str(STATIC / "index.html")],
                             capture_output=True, text=True, timeout=60)
        self.assertIn("ALL PASS", out.stdout, out.stdout + out.stderr)

    def test_show_every_kind_against_a_fake_dom(self):
        out = subprocess.run([JSC, str(Path(__file__).parent / "js" / "test_visuals_dom.js"), "--",
                              str(STATIC / "visuals.js"), str(STATIC / "visuals" / "exo" / "emg_flow.svg")],
                             capture_output=True, text=True, timeout=60)
        self.assertIn("ALL PASS", out.stdout, out.stdout + out.stderr)
        self.assertNotIn("FAIL", out.stdout, out.stdout)


if __name__ == "__main__":
    unittest.main()
