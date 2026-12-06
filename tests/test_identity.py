"""Identity gates: voiceprints, faceprints and the either/both gate. No mic, camera or models needed."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from jarvis.identity import face, gate, voiceprint as vp

R = vp.RATE


def voice(f0, formants, seconds=4.0, seed=0):
    """A crude synthetic 'voice': a buzzy source at pitch f0 shaped by formant resonances, with syllables."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * R)) / R
    f = f0 * (1 + 0.05 * np.sin(2 * np.pi * 3 * t + rng.uniform(0, 6)))
    src = np.sign(np.sin(2 * np.pi * np.cumsum(f) / R)) + 0.05 * rng.standard_normal(t.size)
    spec = np.fft.rfft(src)
    fr = np.fft.rfftfreq(t.size, 1 / R)
    shape = sum(1 / (1 + ((fr - c) / 120) ** 2) for c in formants)
    x = np.fft.irfft(spec * shape, t.size)
    env = (np.sin(2 * np.pi * 2.5 * t) > -0.3).astype(float)  # syllables and gaps
    return (0.1 * x / (np.abs(x).max() + 1e-9) * env).astype(np.float32)


class TempData(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        vp._embedder = None
        self.env = mock.patch.dict(os.environ, {"JARVIS_VOICEPRINT_BACKEND": "builtin", "JARVIS_VOICE_THRESHOLD": "",
                                                "JARVIS_GATE": "", "JARVIS_FACE_THRESHOLD": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        vp._embedder = None


class TestFeatures(TempData):
    def test_fbank_shape_and_silence(self):
        f = vp.fbank(np.zeros(R, np.float32))
        self.assertEqual(f.shape, (98, 80))
        self.assertTrue(np.isfinite(f).all())
        self.assertEqual(vp.fbank(np.zeros(100, np.float32)).shape[0], 0)

    def test_silence_has_no_embedding(self):
        self.assertIsNone(vp.BuiltinEmbedder().embed(np.zeros(2 * R, np.float32)))

    def test_windows_skip_silence(self):
        a = np.concatenate([voice(120, [700, 1200]), np.zeros(6 * R, np.float32)])
        self.assertGreaterEqual(len(vp.windows(a)), 1)
        self.assertLess(len(vp.windows(a)), 5)


class TestVoiceprint(TempData):
    def test_enroll_then_accept_same_reject_other(self):
        store = vp.VoiceprintStore(self.tmp / "vp.json")
        me = np.concatenate([voice(115, [650, 1150, 2500], 4, seed=s) for s in range(12)])
        p = vp.enroll("McKade", me, store)
        self.assertEqual(p.backend, "builtin")
        self.assertGreater(len(p.embeddings), 8)
        self.assertTrue(0.3 <= p.threshold <= 0.7)
        same = vp.verify(voice(115, [650, 1150, 2500], 3, seed=99), store)
        other = vp.verify(voice(230, [900, 2000, 3100], 3, seed=99), store)
        self.assertEqual(same.name, "McKade")
        self.assertGreater(same.score, other.score)
        self.assertTrue(same.ok, same.describe())
        self.assertFalse(other.ok, other.describe())

    def test_store_keeps_only_embeddings_and_is_private(self):
        store = vp.VoiceprintStore(self.tmp / "vp.json")
        vp.enroll("Veronica", np.concatenate([voice(210, [850, 1900], 4, seed=s) for s in range(8)]), store)
        raw = json.loads((self.tmp / "vp.json").read_text())
        self.assertEqual(set(raw["people"]["Veronica"]), {"backend", "threshold", "enrolled", "seconds", "embeddings"})
        self.assertEqual(oct((self.tmp / "vp.json").stat().st_mode & 0o777), "0o600")
        again = vp.VoiceprintStore(self.tmp / "vp.json")
        self.assertIn("Veronica", again.people)
        self.assertTrue(again.remove("veronica"))

    def test_two_people_best_match_wins(self):
        store = vp.VoiceprintStore(self.tmp / "vp.json")
        vp.enroll("McKade", np.concatenate([voice(115, [650, 1150, 2500], 4, seed=s) for s in range(10)]), store)
        vp.enroll("Veronica", np.concatenate([voice(220, [900, 2000, 3100], 4, seed=s) for s in range(10)]), store)
        self.assertEqual(vp.verify(voice(220, [900, 2000, 3100], 3, seed=50), store).name, "Veronica")
        self.assertEqual(vp.verify(voice(115, [650, 1150, 2500], 3, seed=50), store).name, "McKade")

    def test_too_little_speech_refused(self):
        with self.assertRaises(ValueError):
            vp.enroll("X", voice(115, [700], 4), vp.VoiceprintStore(self.tmp / "vp.json"))

    def test_nobody_enrolled_and_wrong_backend(self):
        store = vp.VoiceprintStore(self.tmp / "vp.json")
        self.assertFalse(vp.verify(voice(115, [700]), store).ok)
        store.people["A"] = vp.Person("A", "onnx", [[1.0, 0.0]])
        r = vp.verify(voice(115, [700]), store)
        self.assertIn("re-enroll", r.describe())

    def test_env_threshold_override(self):
        p = vp.Person("A", "builtin", [[0.0]], threshold=0.5)
        with mock.patch.dict(os.environ, {"JARVIS_VOICE_THRESHOLD": "0.9"}):
            self.assertEqual(vp.threshold_for(p), 0.9)
        self.assertEqual(vp.threshold_for(p), 0.5)

    def test_auto_backend_without_model_is_builtin(self):
        with mock.patch.dict(os.environ, {"JARVIS_VOICEPRINT_BACKEND": "auto", "JARVIS_VOICEPRINT_MODEL": "/nope.onnx"}):
            vp._embedder = None
            self.assertEqual(vp.get_embedder().name, "builtin")

    def test_verify_is_fast(self):
        store = vp.VoiceprintStore(self.tmp / "vp.json")
        vp.enroll("McKade", np.concatenate([voice(115, [650, 1150], 4, seed=s) for s in range(8)]), store)
        r = vp.verify(voice(115, [650, 1150], 5, seed=7), store)
        self.assertLess(r.seconds, 0.25)


def V(ok, name="McKade", short=False):
    return SimpleNamespace(ok=ok, name=name, score=0.6 if ok else 0.2, threshold=0.45, short=short,
                           backend="builtin", describe=lambda: f"voice {'ok' if ok else 'no'}")


def F(ok, name="McKade"):
    return SimpleNamespace(ok=ok, name=name, score=0.9 if ok else 0.3, threshold=0.8, cached=False,
                           describe=lambda: f"face {'ok' if ok else 'no'}")


class TestGate(TempData):
    def mk(self, mode, v=True, f=True, **kw):
        return gate.Gate(mode, voice_check=lambda a: V(v), face_check=lambda: F(f), log=False, **kw)

    def test_off_by_default(self):
        self.assertEqual(gate.mode_from_env(), "off")
        self.assertFalse(gate.Gate(log=False).enabled)
        with mock.patch.dict(os.environ, {"JARVIS_GATE": "bogus"}):
            self.assertEqual(gate.mode_from_env(), "off")

    def test_mode_table(self):
        audio = np.zeros(R, np.float32)
        table = {  # (voice ok, face ok) -> allowed for voice / face / either / both
            (True, True): (1, 1, 1, 1), (True, False): (1, 0, 1, 0),
            (False, True): (0, 1, 1, 0), (False, False): (0, 0, 0, 0)}
        for (v, f), want in table.items():
            for mode, w in zip(("voice", "face", "either", "both"), want):
                self.assertEqual(self.mk(mode, v, f).decide(audio).allow, bool(w), (mode, v, f))

    def test_only_needed_checks_run(self):
        called = []
        g = gate.Gate("voice", voice_check=lambda a: called.append("v") or V(True),
                      face_check=lambda: called.append("f") or F(True), log=False)
        g.decide(np.zeros(R, np.float32))
        self.assertEqual(called, ["v"])

    def test_short_reply_sticky(self):
        now = [1000.0]
        results = iter([V(True), SimpleNamespace(**{**V(False).__dict__, "short": True}),
                        SimpleNamespace(**{**V(False).__dict__, "short": True})])
        g = gate.Gate("voice", voice_check=lambda a: next(results), log=False, sticky=60, clock=lambda: now[0])
        a = np.zeros(R, np.float32)
        self.assertTrue(g.decide(a).allow)          # a real request from you
        now[0] += 10
        self.assertTrue(g.decide(a).allow)          # "yes" right after: passes
        now[0] += 500
        self.assertFalse(g.decide(a).allow)         # a short sound much later: scored, rejected

    def test_start_runs_in_background(self):
        fut = self.mk("either", False, True).start(np.zeros(R, np.float32))
        self.assertTrue(fut.result(timeout=5).allow)

    def test_log_has_scores_not_audio(self):
        with mock.patch.object(gate, "LOG", self.tmp / "gate.jsonl"):
            gate.Gate("both", voice_check=lambda a: V(True), face_check=lambda: F(False)).decide(np.ones(R, np.float32))
            row = json.loads((self.tmp / "gate.jsonl").read_text().splitlines()[0])
        self.assertFalse(row["allow"])
        self.assertEqual(set(row), {"t", "mode", "allow", "who", "ms", "voice", "face"})


class TestFace(TempData):
    def test_face_vectors_filters_small_and_profile(self):
        res = {"faces": [{"box": [0, 0, 0.03, 0.03], "print": [1, 0], "yaw": 0},
                         {"box": [0, 0, 0.2, 0.2], "print": [0, 1], "yaw": 1.4},
                         {"box": [0, 0, 0.3, 0.3], "print": [1, 1], "yaw": 0.1},
                         {"box": [0, 0, 0.4, 0.4], "yaw": 0}]}
        vs = face.face_vectors(res)
        self.assertEqual(len(vs), 1)
        np.testing.assert_allclose(vs[0], [1, 1])

    def test_enroll_and_match(self):
        rng = np.random.default_rng(0)
        me = rng.standard_normal(128)
        s = face.FaceprintStore(self.tmp / "f.json")
        s.enroll("McKade", [me + 0.1 * rng.standard_normal(128) for _ in range(4)])
        self.assertTrue(s.match([me + 0.1 * rng.standard_normal(128)]).ok)
        self.assertFalse(s.match([rng.standard_normal(128)]).ok)
        self.assertFalse(s.match([]).ok)
        raw = json.loads((self.tmp / "f.json").read_text())
        self.assertEqual(set(raw["people"]["McKade"]), {"vectors", "threshold", "enrolled"})
        with self.assertRaises(ValueError):
            s.enroll("X", [me])

    def test_checker_reuses_recent_match_and_survives_camera_errors(self):
        now = [0.0]
        grabs = []
        store = mock.Mock()
        store.match.return_value = face.FaceResult("McKade", 0.9, 0.8, True)
        with mock.patch.object(face, "analyze", return_value={"faces": []}):
            c = face.FaceChecker(store, grab=lambda: grabs.append(1) or b"jpg", fresh=20, clock=lambda: now[0])
            self.assertTrue(c.check().ok)
            now[0] = 5
            r = c.check()
            self.assertTrue(r.ok and r.cached)
            self.assertEqual(len(grabs), 1)
            now[0] = 50
            c.grab = lambda: (_ for _ in ()).throw(RuntimeError("camera busy"))
            r = c.check()
        self.assertFalse(r.ok)
        self.assertIn("camera busy", r.describe())


class TestListenWiring(unittest.TestCase):
    def test_rejected_voice_never_reaches_brain(self):
        from jarvis import main
        ears = mock.Mock()
        ears.record.return_value = np.ones(R, np.float32)
        ears.transcribe.return_value = "what's the weather"
        inp = main.Input(SimpleNamespace(wake=False, text=False), ears)
        g = gate.Gate("voice", voice_check=lambda a: V(False), log=False)
        with mock.patch.object(gate, "get", return_value=g), mock.patch.object(main, "chime"), \
                mock.patch.object(main, "KeyWatch") as kw:
            kw.return_value.__enter__.return_value.pressed.return_value = False
            self.assertEqual(inp._listen(), "")
            g2 = gate.Gate("voice", voice_check=lambda a: V(True), log=False)
            with mock.patch.object(gate, "get", return_value=g2):
                self.assertEqual(inp._listen(), "what's the weather")

    def test_gate_off_skips_checks(self):
        from jarvis import main
        ears = mock.Mock()
        ears.record.return_value = np.ones(R, np.float32)
        ears.transcribe.return_value = "hello"
        inp = main.Input(SimpleNamespace(wake=False, text=False), ears)
        g = gate.Gate("off", voice_check=lambda a: self.fail("checked while off"), log=False)
        with mock.patch.object(gate, "get", return_value=g), mock.patch.object(main, "chime"), \
                mock.patch.object(main, "KeyWatch") as kw:
            kw.return_value.__enter__.return_value.pressed.return_value = False
            self.assertEqual(inp._listen(), "hello")


if __name__ == "__main__":
    unittest.main()
