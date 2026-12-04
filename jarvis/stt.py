"""Speech-to-text settings and clean-up shared by Ears: the vocabulary prompt and transcript fixes.

Whisper guesses unusual words from sound alone, so "Jarvis" comes out as "Jonas" or "drivers" and
"Bambu Lab" as "bamboo lab". Two cheap fixes, both on by default:

1. A vocabulary prompt (Whisper's `initial_prompt`): a short line of the words you use, which Whisper reads
   as "what came before" and then favours. Built from DEFAULT_VOCAB, plus JARVIS_STT_VOCAB
   (comma separated) and data/stt_vocab.txt (one per line). Off with JARVIS_STT_PROMPT=off.
2. fix_transcript(): a few narrow, context-checked replacements for misses that still slip through,
   like "Hey drivers," at the start of a request. Off with JARVIS_STT_FIXES=off.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
VOCAB_FILE = DATA / "stt_vocab.txt"

DEFAULT_VOCAB = [
    "Jarvis", "Prompt to Play", "Godot", "Bambu Lab", "ESP32", "Arduino", "ChatGPT", "Claude",
    "Veronica", "Hershey", "Cortez", "sheet music", "night shift",
]
# Whisper copies the style of the prompt, so the chess part is written the way it should come out.
CHESS = "Knight to c3, bishop takes e5, castle kingside."
LEAD = "Hey Jarvis. "
MAX_PROMPT_CHARS = 600  # Whisper keeps only the last ~224 tokens of a prompt anyway


def _on(name: str, default: str = "on") -> bool:
    return os.getenv(name, default).strip().lower() not in {"off", "0", "false", "no"}


def vocab_words() -> list[str]:
    """Default words, then JARVIS_STT_VOCAB, then data/stt_vocab.txt; duplicates dropped, order kept."""
    words = list(DEFAULT_VOCAB)
    words += [w.strip() for w in os.getenv("JARVIS_STT_VOCAB", "").split(",")]
    try:
        words += [l.strip() for l in VOCAB_FILE.read_text().splitlines() if not l.strip().startswith("#")]
    except OSError:
        pass
    seen, out = set(), []
    for w in words:
        if w and w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out


def build_prompt(words: list[str] | None = None) -> str | None:
    """The vocabulary prompt, or None if JARVIS_STT_PROMPT=off."""
    if not _on("JARVIS_STT_PROMPT"):
        return None
    words = vocab_words() if words is None else words
    # Starting with a natural "Hey Jarvis." helped most in testing (projects/stt-upgrade/bench): 15/15 names
    # right vs 14/15 for the bare word list, and 12/15 with no prompt.
    body = ", ".join(words) + ". " + CHESS
    room = MAX_PROMPT_CHARS - len(LEAD)
    return LEAD + (body[-room:] if len(body) > room else body)


# ---------- transcript fixes ----------
# Each one only fires in a context where the misheard version is very unlikely to be what was meant.
# "My printer drivers stopped working" and "The service was slow" are left alone (see tests).
_NAME_MISSES = r"(?:drivers?|travis|jarvis's|service|jonas|javis|jervis|jarvas|garvis|harvis|drabish|charvis)"
_FIXES: list[tuple[re.Pattern, str]] = [
    # "Hey drivers, ..." / "Okay Travis ..." -> "Hey Jarvis, ..."
    (re.compile(rf"^(\W*)(hey|hi|okay|ok|yo)([\s,]+){_NAME_MISSES}\b", re.I), r"\1\2\3Jarvis"),
    # "Drivers, what's the weather?" (the name on its own at the start, followed by a comma)
    (re.compile(rf"^(\W*){_NAME_MISSES}(?=\s*,)", re.I), r"\1Jarvis"),
    # "..., drivers?" / "thanks, Travis." at the very end
    (re.compile(rf"(,\s*){_NAME_MISSES}(?=\W*$)", re.I), r"\1Jarvis"),
    # Brand and project names
    (re.compile(r"\bbamboo\s+lab(?:s|ish|avish)?\b|\bbamboo\s+lavish\b", re.I), "Bambu Lab"),
    (re.compile(r"\b(?:chad|chat|jad)[\s-]*g[\s.-]*[pb][\s.-]*t\b", re.I), "ChatGPT"),
    (re.compile(r"\bprompt\s+(?:to|2|two)\s+play\b", re.I), "Prompt to Play"),
    (re.compile(r"\bgo[\s-]?(?:dot|doh)\b", re.I), "Godot"),
    (re.compile(r"\be\.?\s?s\.?\s?p\.?[\s-]?(?:32|thirty[\s-]two)\b", re.I), "ESP32"),
    # Chess: "night to f3" / "night takes e5" -> knight; "sea three" -> c3
    (re.compile(r"\bnight(s?)(?=\s+(?:to|takes|on)\s+[a-h]\s?[1-8]\b)", re.I), r"knight\1"),
    (re.compile(r"\b(?:sea)\s+(one|two|three|four|five|six|seven|eight|[1-8])\b", re.I), lambda m: "c" + _digit(m.group(1))),
]
_DIGITS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8"}


def _digit(w: str) -> str:
    return _DIGITS.get(w.lower(), w)


def fix_transcript(text: str) -> str:
    """Apply the narrow fixes above (unless JARVIS_STT_FIXES=off)."""
    if not text or not _on("JARVIS_STT_FIXES"):
        return text
    for pat, rep in _FIXES:
        text = pat.sub(rep, text)
    return text
