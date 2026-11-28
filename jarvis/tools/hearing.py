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
