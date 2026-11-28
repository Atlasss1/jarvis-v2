"""Approve risky actions by voice: Jarvis asks out loud and listens for a clear yes or no.

The terminal (y/n) and the HUD buttons keep working at the same time; whichever answers first wins.
Only short answers that *start* with a clear yes or no count ("Yes", "Yeah, do it", "No thanks"), so
music or a TV in the background is unlikely to approve anything. Anything else is ignored and Jarvis
keeps listening until the request is answered or times out (then it counts as declined).

Turn it off with JARVIS_VOICE_APPROVAL=off (then it's terminal or HUD only, as before).
"""
from __future__ import annotations

import os
import re
import time
from typing import Callable, Optional

MAX_WORDS = 6          # longer than this is a sentence, not an answer
LISTEN_SECONDS = 180   # after this with no answer, the request is declined

YES = {"yes", "yeah", "yep", "yup", "yea", "ya", "sure", "ok", "okay", "approve", "approved",
       "affirmative", "absolutely", "definitely", "certainly", "correct", "proceed"}
YES_PHRASES = ("do it", "go ahead", "go for it", "please do", "sounds good", "of course",
               "let's do it", "lets do it", "make it so", "you may", "you can")
NO = {"no", "nope", "nah", "don't", "dont", "stop", "cancel", "decline", "declined", "negative",
      "wait", "hold", "skip"}
NO_PHRASES = ("not now", "never mind", "nevermind", "leave it", "not yet", "better not")
# A negative word anywhere makes a "yes" ambiguous ("yeah, no", "okay don't")
NEGATIONS = NO | {"not", "never", "later"}


def enabled() -> bool:
    return os.getenv("JARVIS_VOICE_APPROVAL", "on").strip().lower() not in {"off", "0", "false", "no"}


def parse_answer(text: str) -> Optional[bool]:
    """True for a clear yes, False for a clear no, None if it isn't a clear answer."""
    words = re.findall(r"[a-z']+", text.lower().replace("’", "'"))
    while words[:1] in (["hey"], ["jarvis"], ["um"], ["uh"], ["oh"], ["well"]):
        words = words[1:]
    if not words or len(words) > MAX_WORDS:
        return None
    joined = " ".join(words) + " "  # trailing space so "you can" doesn't match "you can't"
    yes = words[0] in YES or joined.startswith(tuple(p + " " for p in YES_PHRASES))
    no = words[0] in NO or joined.startswith(tuple(p + " " for p in NO_PHRASES))
    if yes and not no and not any(w in NEGATIONS for w in words):
        return True
    if no and not yes:
        return False
    return None


def spoken_question(question: str) -> str:
    """A short sayable version of an approval question (its first line, without code or symbols)."""
    first = question.strip().splitlines()[0] if question.strip() else "May I go ahead?"
    return re.sub(r"[`$*_#>]", "", first).strip()


def listen(ears, aid: str, bus, deadline: float, say: Callable[[str], None] = lambda s: None,
           log: Callable[[str], None] = print) -> Optional[bool]:
    """Listen for a spoken answer to approval `aid` until it's answered (by voice, terminal or HUD) or
    `deadline` passes. Records the answer on the bus and returns it, or None if it wasn't answered by voice."""
    def settled() -> bool:
        return bus.answer_for(aid) is not None or (bus.approval or {}).get("id") != aid

    asked_again = False
    while not settled() and time.time() < deadline:
        # stop() is only checked before speech starts; max_seconds keeps a long sentence from holding the mic
        audio = ears.record(max_seconds=6, start_timeout=5, stop=settled)
        if audio is None or settled():
            return None
        text = ears.transcribe(audio)
        if not text:
            continue
        ok = parse_answer(text)
        if ok is None:
            log(f'(heard "{text}": not a clear yes or no)')
            if not asked_again and len(text.split()) <= MAX_WORDS * 2:
                asked_again = True
                say("Sorry, was that a yes or a no?")
            continue
        if bus.answer(aid, ok):
            log(f'{"yes" if ok else "no"} (said: "{text}")')
            return ok
        return None
    return None
