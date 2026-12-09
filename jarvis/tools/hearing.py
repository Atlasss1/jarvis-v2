"""Echo cancellation on/off by voice ("turn echo cancellation on"). Off by default; see README › Echo cancellation."""
from .registry import tool


@tool("Turn echo cancellation on or off, or check it. With it on, Jarvis's microphone subtracts whatever the "
      "Mac itself is playing (music, videos, Jarvis's own voice), so it doesn't mistake that for the user. "
      "Only change it when the user asks.",
      {"action": {"type": "string", "enum": ["on", "off", "status"]}})
def echo_cancellation(action: str) -> str:
    from .. import voice
    ears = voice.current
    if ears is None:
        return "Voice input isn't running (typing mode), so there's no microphone to clean up."
    if action == "status":
        echo = ears.echo
        if not echo or not echo.running:
            return "Echo cancellation is off."
        s = echo.stats()
        return (f"Echo cancellation is on (mic {s['mic_device']}). Right now the mic is at {s['mic_db']} dB, "
                f"the Mac is playing at {s['ref_db']} dB and the cleaned signal is {s['out_db']} dB.")
    return ears.set_echo_cancellation(action == "on")


@tool("Report on Jarvis's own voice: which engine is speaking (ElevenLabs or macOS say, and why it fell back), "
      "ElevenLabs characters/credits used per day, how many recent sentences cut out (stopped early or went silent "
      "mid-sentence), when, and what was going on (Mac load, output device, echo-helper restarts). Use when the "
      "user asks why Jarvis's audio cuts out, whether it has been cutting out, or how many ElevenLabs credits "
      "Jarvis has used.",
      {"last": {"type": "integer", "description": "how many recent log lines to look at (default 300)"}}, required=[])
def speech_report(last: int = 300) -> str:
    from .. import tts
    log = tts.SpeechLog()
    recs = log.recent(max(10, min(int(last or 300), 5000)))
    events = [r for r in recs if r.get("kind") == "event"]
    text = tts.summarize(recs)
    if events:
        text += "\nAudio events: " + "; ".join(f"{e['t']} {e.get('event')}" + (f" ({e['detail']})" if e.get("detail") else "")
                                             for e in events[-5:])
    from .. import eleven
    text += f"\nVoice engine: {eleven.engine()}" + (f" (voice {eleven.voice_id()}, {eleven.model_id()})"
                                                    if eleven.engine() == "eleven" else " (macOS say)")
    text += "\n" + eleven.Usage().summary()
    return text + f"\n(Log: {tts.LOG_PATH})"
