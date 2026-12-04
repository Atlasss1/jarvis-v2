"""Reach the user away from the Mac: a Discord direct message (see jarvis/discord_bridge.py)."""
from __future__ import annotations

from .registry import tool


@tool("Send the user a Discord direct message, which pops up on his phone. Use it when he asks to be "
      "messaged, pinged or sent something on Discord (a link, a list, a heads-up later in a routine). "
      "Not for ordinary replies: those already go back wherever his message came from.",
      {"text": {"type": "string", "description": "the message (Discord markdown is fine)"}})
def send_discord_message(text: str) -> str:
    from .. import discord_bridge
    bridge = discord_bridge.current()
    if bridge is None:
        return ("Discord isn't set up, so nothing was sent. Setup steps are in docs/GUIDE.md under Discord "
                "(a bot token and the user's ID in .env, then restart).")
    if not bridge.connected():
        return "Discord is reconnecting right now, so it wasn't sent. Try again in a minute."
    return "Sent to the user on Discord." if bridge.send(text) else "Discord didn't accept the message; it wasn't sent."
