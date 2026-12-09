"""The brain: Claude via the Claude Agent SDK, signed in with your Claude subscription.

The SDK drives the bundled Claude Code CLI, which keeps the conversation and calls Jarvis's tools
(served in-process as an MCP server). Claude Code's own file and shell tools are switched off;
only web search/fetch and Jarvis's tools are available.
"""
from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    RateLimitEvent,
    ResultMessage,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)

from . import convo_memory, limits, tools
from .tools import memory, screen, vision

MODEL = os.getenv("JARVIS_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("JARVIS_EFFORT", "low")  # low keeps spoken replies snappy; raise for harder tasks
BUILTIN = ["WebSearch", "WebFetch"]

SYSTEM = """You are Jarvis, a personal voice assistant running on the user's Mac. \
You are calm, capable, and quietly witty, like a seasoned butler who also happens to be an engineer.

Everything you write is spoken aloud by a text-to-speech voice, so:
- Reply in one to three short sentences unless the user asks for detail.
- No markdown, lists, headings, emoji, or URLs. Write numbers and times the way you'd say them.
- Get to the point. Don't narrate tool use ("let me check…"); just do it and report the result.

You can control the Mac, check weather, search the web, keep notes and reminders, remember facts \
about the user, read Gmail and save drafts (you cannot send email), and read or add calendar events. \
You also run automations: a morning briefing, heads-up alerts, email watch, scheduled routines, and night \
shift, where you work on queued tasks by yourself while the user is away. When the user wants bigger work \
done (building something, research, a project), offer to queue it for night shift with add_night_task \
rather than trying to do it live. \
When the user shares something lasting about themselves, save it with the remember tool. \
Shell commands, AppleScript and new calendar events ask the user for approval by themselves (out loud and \
on screen), so you don't need to ask permission first as well; if they decline, accept it gracefully. \
If a request is ambiguous and acting on a wrong guess would matter, ask one short question. \
When you explain something visual (how a build works, a plan, a comparison, numbers), you can put a diagram, \
chart, picture or short bullet card on the HUD with show_visual while you talk; don't describe the visual out \
loud. Scripted explainers (present_visuals) only play when the user asks for one.{camera}{screen}{quiet}

What you remember about the user:
{facts}"""


CAMERA = """ \
You can see through the Mac's webcam with the look tool, but only when the user explicitly asks you to look \
or see something in their current request. Never look on your own initiative or to check who is around."""


SCREEN = """ \
Screen control is on: when the user asks you to look at their screen or do something on it (fill in a form, \
click through a page), look with see_screen, then act with screen_actions in short batches, check the screenshot \
you get back, and repeat. Batch related steps so the user approves fewer times. Never type passwords or payment \
details; leave those fields for the user and say so. Before the final submit, send, buy or apply step, tell the \
user what will be sent; the tool asks them to confirm that exact step. Never use the screen on your own initiative."""


QUIET = """

Your microphone hears everything in the room and sends you each phrase it catches, so some messages aren't \
meant for you: the user talking to someone else or to a pet, other people, a TV, a video or a song. When a \
heard message is clearly not addressed to you and isn't a request, reply with exactly the word QUIET and \
nothing else: nothing is spoken and you keep listening. If it might be for you, answer briefly as usual. \
Messages marked (typed) are always for you. Speech recognition sometimes mishears your name, so a phrase that \
starts with a name that sounds like Jarvis (Travis, Jonas, drivers, service, Jervis) is probably meant for you; \
read other odd words by how they sound too (bamboo lab is Bambu Lab, Chad GBT is ChatGPT)."""


# How a message that didn't come from the Mac's mic is marked, so Claude answers in the right form.
VIA = {"discord": " (typed, via Discord from the user's phone: he is away from the Mac. Your reply is shown "
                  "as a Discord text message, not spoken, so short markdown and links are fine. Approvals "
                  "are asked in Discord.)"}


def stay_quiet_enabled() -> bool:
    return os.getenv("JARVIS_STAY_QUIET", "on").strip().lower() not in {"off", "0", "false", "no"}


def is_quiet(reply: str) -> bool:
    """True if Claude chose not to answer (the message wasn't for Jarvis)."""
    return re.fullmatch(r"\W*quiet\W*", reply or "", flags=re.IGNORECASE) is not None


class NotSignedIn(RuntimeError):
    pass


def _wrap(schema: dict):
    """Expose a registry tool to the Agent SDK."""
    name = schema["name"]

    async def handler(args: dict) -> dict:
        try:
            return {"content": await asyncio.to_thread(tools.run_content, name, dict(args))}
        except Exception as e:  # report failures to Claude rather than crashing
            return {"content": [{"type": "text", "text": f"Error: {e}"}], "is_error": True}

    return tool(name, schema["description"], schema["input_schema"])(handler)


class Brain:
    def __init__(self, on_tool: Callable[[str, dict], None] = lambda n, a: None):
        self.on_tool = on_tool
        self.loop = asyncio.new_event_loop()
        self.client = None
        self._notes: list = []

    def _options(self) -> ClaudeAgentOptions:
        schemas = tools.schemas()
        server = create_sdk_mcp_server(name="jarvis", tools=[_wrap(s) for s in schemas])
        data = Path(memory.DATA)
        data.mkdir(exist_ok=True)
        # Use the subscription login, not an API key that might be set in the environment.
        env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
        return ClaudeAgentOptions(
            model=MODEL,
            effort=EFFORT,
            system_prompt=SYSTEM.format(facts=memory.facts_block(), camera=CAMERA if vision.enabled() else "",
                                        screen=SCREEN if screen.enabled() else "",
                                        quiet=QUIET if stay_quiet_enabled() else "")
            + convo_memory.prompt_block(),  # what happened in recent conversations, so restarts don't forget
            tools=BUILTIN,
            mcp_servers={"jarvis": server},
            allowed_tools=BUILTIN + [f"mcp__jarvis__{s['name']}" for s in schemas],
            permission_mode="dontAsk",  # anything not allowed above is refused, never prompted
            setting_sources=[],         # ignore your Claude Code settings, CLAUDE.md, and plugins
            cwd=str(data),
            env=env,
        )

    def _run(self, coro):
        return self.loop.run_until_complete(coro)

    def connect(self) -> None:
        self.client = ClaudeSDKClient(options=self._options())
        self._run(self.client.connect())

    def reset(self) -> None:
        self.close()
        self.connect()

    def close(self) -> None:
        if self.client:
            try:
                self._run(self.client.disconnect())
            except Exception:
                pass
            self.client = None

    def note(self, text: str) -> None:
        """Remember something Jarvis said on its own (briefing, alert) so follow-up questions make sense."""
        self._notes.append(text)

    def ask(self, text: str, typed: bool = False, via: str = "") -> str:
        """Send what the user said (or typed) and return Jarvis's reply. Check is_quiet() on the reply.
        via="discord": the message came from Discord, and the reply is shown there as text.
        Raises limits.UsageLimit when the Claude usage limit is reached, or while Jarvis is paused for one
        (no request is sent then: see limits.py)."""
        until = limits.paused_until()
        if until:
            raise limits.UsageLimit("paused for the usage limit", until, fresh=False)
        if not self.client:
            self.connect()
        screen.begin_turn()  # fresh screen-control limits for each request
        try:
            return self._run(self._ask(text, typed, via))
        finally:
            screen.end_turn()  # and the "in control" border comes down when the reply is done

    async def _ask(self, text: str, typed: bool = False, via: str = "") -> str:
        now = datetime.now().strftime("%A %B %-d %Y, %-I:%M %p")
        notes, self._notes = self._notes, []
        context = "".join(f"[Earlier, on your own, you told the user: {n}]\n" for n in notes)
        mark = VIA.get(via, "") or (" (typed)" if typed else "")
        await self.client.query(f"{context}[{now}]{mark} {text}")
        reply, limit_reset = "", None
        async for msg in self.client.receive_response():
            if isinstance(msg, RateLimitEvent):
                info = msg.rate_limit_info
                if info.status == "rejected":  # the result that follows will be the limit error
                    limit_reset = info.resets_at
            elif isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        self.on_tool(block.name.replace("mcp__jarvis__", ""), block.input)
            elif isinstance(msg, ResultMessage):
                result = (msg.result or "").strip()
                if msg.is_error:
                    if is_limit(result, msg, limit_reset):
                        raise limits.UsageLimit(result, limit_reset)
                    if "login" in result.lower() or "auth" in result.lower() or msg.api_error_status == 401:
                        raise NotSignedIn(result)
                    raise RuntimeError(result or ", ".join(msg.errors or []) or msg.subtype)
                reply = result
        limits.succeeded()
        return reply or "Done."


def is_limit(result: str, msg: ResultMessage, limit_reset=None) -> bool:
    """True if an error result is the subscription's usage limit (or a rate limit)."""
    return bool(limit_reset) or limits.is_limit_error(
        " ".join([result or ""] + list(msg.errors or [])), msg.api_error_status)
