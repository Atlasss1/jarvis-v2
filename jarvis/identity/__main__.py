"""Enroll and test voiceprints and faces. Run from ~/jarvis:

  .venv/bin/python -m jarvis.identity enroll-voice McKade            # read aloud for ~60 s
  .venv/bin/python -m jarvis.identity enroll-voice Veronica --file v.m4a   # or from a recording
  .venv/bin/python -m jarvis.identity test-voice                     # live: prints who and the score
  .venv/bin/python -m jarvis.identity enroll-face McKade a.jpg b.jpg c.heic   # or --webcam 5
  .venv/bin/python -m jarvis.identity test-face                      # one webcam check
  .venv/bin/python -m jarvis.identity list | forget NAME [--face]
"""
from __future__ import annotations

import argparse
import sys
import time

import numpy as np

from . import voiceprint as vp

PASSAGE = [
    "Hey Jarvis, what's on my calendar tomorrow, and is it going to snow in Cortez?",
    "Start the night shift and finish the platformer level before I get back.",
    "The quick brown fox jumps over the lazy dog, then naps by the warm fire.",
    "Open the Holo-Viewer and show me the elbow brace in fit mode.",
    "Remind me to order the MyoWare sensor and the ESP32 on Monday.",
    "Read me the last three comments on episode seven, and pin the vote.",
    "I'd like a pizza with mushrooms, peppers, and extra cheese, please.",
    "Count with me: one, two, three, four, five, six, seven, eight, nine, ten.",
    "Turn the volume down, then tell me something interesting about space.",
    "Now just talk normally for a bit about your day, the way you'd talk to Jarvis.",
]


def record_seconds(seconds: float) -> np.ndarray:
    import sounddevice as sd

    audio = sd.rec(int(seconds * vp.RATE), samplerate=vp.RATE, channels=1, dtype="float32")
    t0, shown = time.time(), -1
    per = seconds / len(PASSAGE)
    while time.time() - t0 < seconds:
        i = min(len(PASSAGE) - 1, int((time.time() - t0) / per))
        if i != shown:
            print(f"  [{int(seconds - (time.time() - t0)):2d}s left]  {PASSAGE[i]}", flush=True)
            shown = i
        time.sleep(0.1)
    sd.wait()
    return audio[:, 0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m jarvis.identity")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll-voice"); e.add_argument("name"); e.add_argument("--file")
    e.add_argument("--seconds", type=float, default=60); e.add_argument("--append", action="store_true")
    t = sub.add_parser("test-voice"); t.add_argument("--file"); t.add_argument("--rounds", type=int, default=10)
    ef = sub.add_parser("enroll-face"); ef.add_argument("name"); ef.add_argument("photos", nargs="*")
    ef.add_argument("--webcam", type=int, default=0, help="take this many webcam shots instead of photos")
    sub.add_parser("test-face")
    sub.add_parser("list")
    f = sub.add_parser("forget"); f.add_argument("name"); f.add_argument("--face", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "enroll-voice":
        if a.file:
            audio = vp.load_audio(a.file)
        else:
            print(f"Recording {a.seconds:.0f} s. Read each line aloud in your normal voice, at your usual spot:")
            audio = record_seconds(a.seconds)
        p = vp.enroll(a.name, audio, append=a.append)
        print(f"Enrolled {p.name}: {len(p.embeddings)} windows from {p.seconds:.0f} s, backend {p.backend}, "
              f"personal threshold {p.threshold}.  Now try:  python -m jarvis.identity test-voice")
    elif a.cmd == "test-voice":
        import sounddevice  # noqa: F401  (fail early if no audio)
        from ..voice import Ears
        store = vp.VoiceprintStore()
        if a.file:
            r = vp.verify(vp.load_audio(a.file), store)
            print(r.describe(), f"[{r.backend}, {r.seconds * 1000:.0f} ms]")
            return 0
        ears = Ears.__new__(Ears); ears.echo = None  # just the recorder, no speech model needed
        for _ in range(a.rounds):
            print("Say something…", flush=True)
            audio = ears.record(start_timeout=15)
            if audio is None or not audio.size:
                continue
            r = vp.verify(audio, store)
            flag = "ACCEPT" if r.ok else "reject"
            print(f"  {flag}  {r.describe()}{'  (short)' if r.short else ''}  [{r.backend}, {r.seconds * 1000:.0f} ms]")
    elif a.cmd == "enroll-face":
        from . import face
        vecs = []
        sources = [("webcam", None)] * a.webcam if a.webcam else [(p, p) for p in a.photos]
        for label, path in sources:
            res = face.analyze(path=path) if path else face.analyze(face.webcam_jpeg(warmup=1.0))
            v = face.face_vectors(res)
            print(f"  {label}: {len(res.get('faces', []))} face(s){'' if v else ' (none usable)'}")
            if v:
                vecs.append(v[0])
            if not path:
                time.sleep(1.0)  # turn your head a little between shots
        p = face.FaceprintStore().enroll(a.name, vecs)
        print(f"Enrolled {a.name}'s face from {len(vecs)} pictures, threshold {p['threshold']} "
              f"(only the numbers are saved, in data/faceprints.json).")
    elif a.cmd == "test-face":
        from . import face
        r = face.FaceChecker(fresh=0).check()
        print(("ACCEPT  " if r.ok else "reject  ") + r.describe(), f"[{r.seconds:.2f} s]")
    elif a.cmd == "list":
        from . import face
        for p in vp.VoiceprintStore().people.values():
            print(f"voice  {p.name:12s} {p.backend:8s} {len(p.embeddings)} windows, {p.seconds:.0f} s, "
                  f"threshold {p.threshold}, {p.enrolled}")
        for n, p in face.FaceprintStore().people.items():
            print(f"face   {n:12s} {len(p['vectors'])} pictures, threshold {p['threshold']}, {p['enrolled']}")
        print(f"gate mode: {__import__('jarvis.identity.gate', fromlist=['x']).mode_from_env()}")
    elif a.cmd == "forget":
        if a.face:
            from . import face
            s = face.FaceprintStore(); ok = s.people.pop(a.name, None) is not None; s.save()
        else:
            s = vp.VoiceprintStore(); ok = s.remove(a.name); s.save()
        print("Forgotten." if ok else f"No {'face' if a.face else 'voiceprint'} for {a.name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
