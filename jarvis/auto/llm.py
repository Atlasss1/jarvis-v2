"""One-off Claude calls for background jobs, separate from the main conversation."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Iterable, Optional

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, create_sdk_mcp_server, query

from .. import brain, limits
from ..tools import registry

# Jarvis tools that are safe to run with nobody watching: they read things, or only create
# things that are easy to review and undo (notes, reminders, drafts). Nothing that needs approval.
SAFE_TOOLS = [
    "get_weather", "news_headlines", "list_events", "list_reminders", "add_reminder",
    "list_notes", "add_note", "remember", "list_emails", "read_email", "draft_email",
    "system_status", "list_night_tasks", "update_night_task",
]

SPOKEN_STYLE = (
    "You are Jarvis, a calm, quietly witty personal assistant on the user's Mac. What you write is "
    "spoken aloud, so use plain sentences: no markdown, lists, emoji, or URLs, and say numbers and "
    "times the way a person would. Be brief."
)


def tool_server(names: Iterable[str]):
    schemas = [s for s in registry.schemas() if s["name"] in set(names)]
    server = create_sdk_mcp_server(name="jarvis", tools=[brain._wrap(s) for s in schemas])
    return server, [f"mcp__jarvis__{s['name']}" for s in schemas]


def ask(prompt: str, system: str = SPOKEN_STYLE, tools: Optional[Iterable[str]] = None,
        web: bool = False, effort: str = "low", max_turns: int = 20) -> str:
    """Run one prompt to completion and return Claude's final text. Blocks the calling thread.
    Raises limits.UsageLimit (a RuntimeError) on the usage limit, and right away while Jarvis is paused
    for one, so background jobs don't keep hitting it."""
    until = limits.paused_until()
    if until:
        raise limits.UsageLimit("paused for the usage limit", until, fresh=False)
    builtin = ["WebSearch", "WebFetch"] if web else []
    servers, allowed = {}, list(builtin)
    if tools:
        server, names = tool_server(tools)
        servers, allowed = {"jarvis": server}, allowed + names
    data = Path(registry.__file__).resolve().parents[2] / "data"
    data.mkdir(exist_ok=True)
    options = ClaudeAgentOptions(
        model=brain.MODEL, effort=effort, system_prompt=system, tools=builtin, mcp_servers=servers,
        allowed_tools=allowed, permission_mode="dontAsk", setting_sources=[], cwd=str(data),
        max_turns=max_turns, env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""},
    )

    async def run() -> str:
        text = ""
        async for msg in query(prompt=prompt, options=options):
            if isinstance(msg, ResultMessage):
                if msg.is_error:
                    if brain.is_limit(msg.result or "", msg):
                        e = limits.UsageLimit(msg.result or "usage limit")
                        limits.hit(e)
                        raise e
                    raise RuntimeError(msg.result or msg.subtype)
                text = (msg.result or "").strip()
        return text

    return asyncio.run(run())
