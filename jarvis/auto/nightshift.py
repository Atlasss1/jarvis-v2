"""Night shift: while you're away, Jarvis keeps working on queued tasks and recent projects on its own.

Guardrails (no approvals are asked for, so these are what keep it safe):
- Bash runs in Claude Code's sandbox, and file edits are only allowed inside ~/jarvis-nightshift.
- Jarvis's own code is changed only in a separate clone there, on a nightshift/<date> branch.
  Nothing reaches ~/jarvis until you merge it.
- Its Jarvis tools are the safe set: reading things, notes, reminders, email drafts. It can't send
  anything, run unsandboxed commands, or use tools that normally need your approval.
- It writes a report you get in the morning briefing, listing what it did and what it left for you.
"""
from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, RateLimitEvent, ResultMessage,
                               ToolUseBlock)

from .. import brain, limits
from ..hud import bus
from ..hud.bus import recent_conversation
from . import llm, presence, store

HOME = Path.home()
ROOT = HOME / "jarvis-nightshift"
MAIN_REPO = Path(__file__).resolve().parents[2]
CLONE = ROOT / "jarvis"

BUILTIN = ["Read", "Glob", "Grep", "Edit", "Write", "Bash", "WebSearch", "WebFetch", "TodoWrite"]

SYSTEM = f"""You are Jarvis, the user's personal assistant, working the night shift on their Mac while they're away.
Nobody is available to answer questions or approve anything, so work autonomously: when something is \
ambiguous, make your best reasonable guess, note the assumption in your report, and keep going. Prefer \
progress that is easy to review and undo.

Where you can work:
- Your workspace is {ROOT}. You can only create or edit files there, and shell commands run in a sandbox.
- {CLONE} is a git clone of your own code (the real copy is {MAIN_REPO}, which you can read but not change). \
You're on a fresh nightshift branch; commit your work there in small, well-described commits. The user \
reviews and merges it in the morning.
- Put other projects under {ROOT}/projects/<name>/.
- To run Python, use {MAIN_REPO}/.venv/bin/python (e.g. with PYTHONPATH={CLONE}). Don't start Jarvis \
itself, play audio, or open apps. You can't install packages into that environment; if you need one, \
say so in the report.
- You can't send email or messages yourself. Drafting emails, adding notes and reminders are fine when clearly useful.
- If a task asks you to message the user (e.g. "send me a Discord message with the links"), write that \
message, in plain Markdown under 1,800 characters, to {ROOT}/reports/<today's date>.discord.md. When the \
shift ends, Jarvis DMs it to the user on Discord (only to the user; nobody else can receive it).

Your report is the most important output. Keep {ROOT}/reports/<today's date>.md up to date as you go \
(write it early and update it, in case you're stopped partway): what you worked on, what's done, what's \
half done, decisions and assumptions you made, anything you skipped because it needed the user, and exactly \
how to try or merge your work. Mark each queued task with update_night_task when you finish or get stuck."""


class NightShift:
    def __init__(self):
        self.active = False
        self.reason = ""
        self.started_at = 0.0
        self.error = ""  # why the last run failed, if it did
        self.limited = False  # the last run stopped on the Claude usage limit
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ control
    def start(self, reason: str) -> str:
        if self.active:
            return "Night shift is already running."
        self.active, self.reason, self.started_at = True, reason, time.time()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="night-shift", daemon=True)
        self._thread.start()
        publish_status()
        return "Night shift started."

    def stop(self, reason: str = "stopped") -> str:
        if not self.active:
            return "Night shift isn't running."
        self.reason = reason
        self._stop.set()
        return "Stopping night shift. I'll wrap up and write the report."

    # ------------------------------------------------------------ work
    def _run(self) -> None:
        date = datetime.now().strftime("%Y-%m-%d")
        report = ROOT / "reports" / f"{date}.md"
        self.error, self.limited = "", False
        try:
            branch = prepare_workspace(date)
            asyncio.run(self._work(date, branch, report))
        except Exception as e:  # never take Jarvis down with it
            self.error = repr(e)
            _append_log(date, f"ERROR {e!r}")
            bus.tool("night_shift_error", {"error": str(e)[:300]})
        finally:
            try:
                # Only announce a report this run actually wrote. A run that failed straight away (e.g. a
                # usage or rate limit) used to re-announce the previous report's first line on every
                # retry ("Night shift finished. # Night shift report: Sunday...", dozens of times a night).
                summary = _summarize(report) if report_written_since(report, self.started_at) else ""
                if not summary and self.error:
                    bus.tool("night_shift_error", {"error": self.error[:300]})
                deliver_owner_message(owner_message_path(report), self.started_at)
                if summary:
                    store.set_state("night_report_unread", summary)
                    store.set_state("night_report_path", str(report))
                    quiet = presence.in_window(store.settings()["night_window"]) or not presence.present(300)
                    announce("Night shift finished. " + summary.split("\n")[0][:300], quiet=quiet)
            finally:
                try:  # the scheduler uses this to avoid rerunning right away for the same tasks
                    store.set_state("night_ended_at", time.time())
                    if self.limited and self.reason.startswith("overnight"):
                        # Stopped by the usage limit: let tonight's shift start again once it resets
                        # (the scheduler waits while limits.paused()). It continues the same branch.
                        store.set_state("night_started_for", None)
                except Exception:
                    pass
                self.active = False
                publish_status()

    async def _work(self, date: str, branch: str, report: Path) -> None:
        tasks = [t for t in store.load()["night_tasks"] if t["status"] == "open"]
        convo = recent_conversation(hours=36, limit=80)
        task_text = "\n".join(f"- [{t['id']}] {t['task']}" for t in tasks) or "(none queued)"
        convo_text = "\n".join(f"{m['role']}: {m['text']}" for m in convo) or "(no recent conversation)"
        prompt = (
            f"It's {datetime.now():%A %B %-d, %-I:%M %p}. Night shift is starting ({self.reason}).\n"
            f"Branch in {CLONE}: {branch}\nReport file: {report}\n\n"
            f"Queued tasks (do these first, in order):\n{task_text}\n\n"
            "If there are no queued tasks, look at the recent conversation below for anything the user "
            "was working on or said they wanted, and make useful progress on the most valuable one. If "
            "nothing is worth doing, write a short report saying so and stop.\n\n"
            f"Recent conversation with the user:\n{convo_text}"
        )
        server, jarvis_tools = llm.tool_server(llm.SAFE_TOOLS)
        root = str(ROOT)
        options = ClaudeAgentOptions(
            model=brain.MODEL,
            effort="high",
            system_prompt=SYSTEM,
            tools=BUILTIN,
            mcp_servers={"jarvis": server},
            allowed_tools=["Read", "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite", "Bash",
                           f"Edit(/{root}/**)", f"Write(/{root}/**)", *jarvis_tools],
            permission_mode="dontAsk",  # anything not allowed above is refused, never asked
            sandbox={
                "enabled": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                "network": {"allowedDomains": ["pypi.org", "files.pythonhosted.org", "github.com",
                                               "codeload.github.com", "objects.githubusercontent.com",
                                               "registry.npmjs.org"]},
            },
            setting_sources=[],
            cwd=root,
            max_turns=300,
            env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""},
        )
        _append_log(date, f"START {self.reason} branch={branch}")
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)
            watcher = asyncio.create_task(self._watch_stop(client))
            limit_reset = None
            try:
                async for msg in client.receive_response():
                    if isinstance(msg, RateLimitEvent):
                        if msg.rate_limit_info.status == "rejected":
                            limit_reset = msg.rate_limit_info.resets_at
                    elif isinstance(msg, AssistantMessage):
                        for block in msg.content:
                            if isinstance(block, ToolUseBlock):
                                name = block.name.replace("mcp__jarvis__", "")
                                brief = {k: (str(v)[:160]) for k, v in (block.input or {}).items()}
                                bus.tool(f"night · {name}", brief)
                                _append_log(date, f"TOOL {name} {brief}")
                    elif isinstance(msg, ResultMessage):
                        _append_log(date, f"END {msg.subtype} turns={msg.num_turns} error={msg.is_error}")
                        if msg.is_error:  # say why, so a run that dies in one turn isn't a mystery
                            self.error = result_error_text(msg)
                            _append_log(date, f"ERROR_RESULT {self.error}")
                            if brain.is_limit(msg.result or "", msg, limit_reset):
                                self.limited = True
                                until = limits.hit(msg.result or self.error, limit_reset)
                                _append_log(date, f"USAGE_LIMIT paused until {datetime.fromtimestamp(until):%H:%M}")
            finally:
                watcher.cancel()

    async def _watch_stop(self, client) -> None:
        while True:
            await asyncio.sleep(2)
            if self._stop.is_set():
                await client.interrupt()
                return


def prepare_workspace(date: str) -> str:
    """Make ~/jarvis-nightshift with a fresh clone of Jarvis on a nightshift/<date> branch."""
    for sub in ("projects", "reports", "logs"):
        (ROOT / sub).mkdir(parents=True, exist_ok=True)
    git = lambda *a: subprocess.run(["git", "-C", str(CLONE), *a], capture_output=True, text=True)  # noqa: E731
    if not (CLONE / ".git").exists():
        subprocess.run(["git", "clone", "-q", str(MAIN_REPO), str(CLONE)], check=True, capture_output=True)
    if git("status", "--porcelain").stdout.strip():  # leftovers from last time: keep them on that branch
        git("add", "-A")
        git("-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "commit", "-qm", "Night shift: unfinished work")
    git("fetch", "-q", "origin")
    branch = f"nightshift/{date}"
    if git("rev-parse", "--verify", "-q", branch).returncode == 0:
        git("checkout", "-q", branch)  # second session the same night continues the same branch
    else:
        git("checkout", "-q", "-b", branch, f"origin/{_base_branch(git)}")
    git("config", "user.name", "Jarvis (night shift)")
    git("config", "user.email", "jarvis@localhost")
    return branch


def _base_branch(git) -> str:
    """Start the night's branch from whatever ~/jarvis has checked out (the code that's actually running),
    falling back to main. Basing it on main alone meant night shift worked on stale code whenever the
    user was running a feature branch."""
    out = subprocess.run(["git", "-C", str(MAIN_REPO), "rev-parse", "--abbrev-ref", "HEAD"],
                         capture_output=True, text=True)
    name = out.stdout.strip()
    if out.returncode == 0 and name and name != "HEAD" and \
            git("rev-parse", "--verify", "-q", f"origin/{name}").returncode == 0:
        return name
    return "main"


def _append_log(date: str, line: str) -> None:
    (ROOT / "logs").mkdir(parents=True, exist_ok=True)
    with (ROOT / "logs" / f"{date}.log").open("a") as f:
        f.write(f"{datetime.now():%H:%M:%S} {line}\n")


def report_written_since(report: Path, started_at: float) -> bool:
    """Did this run write (or update) the report? Allows 2 s of clock/filesystem slack."""
    try:
        return report.stat().st_mtime >= started_at - 2
    except OSError:
        return False


OWNER_MESSAGE_LIMIT = 6000  # Discord splits long messages; this just stops a runaway file


def owner_message_path(report: Path) -> Path:
    """reports/<date>.md -> reports/<date>.discord.md: the message night shift wants DMed to the user."""
    return report.with_name(report.stem + ".discord.md")


def deliver_owner_message(path: Path, started_at: float) -> str:
    """DM the message this run left for the user (see SYSTEM). Returns "sent", "fallback" or "" (nothing to send).
    Only a file written during this run counts, so a later run the same day doesn't send it again.
    Without Discord it becomes a quiet announcement, so it still reaches the morning briefing."""
    if not report_written_since(path, started_at):
        return ""
    try:
        text = path.read_text().strip()[:OWNER_MESSAGE_LIMIT]
    except OSError:
        return ""
    if not text:
        return ""
    if bus.message_owner(text):
        return "sent"
    announce("Night shift left you a message (Discord isn't connected): " + text[:250], quiet=True)
    return "fallback"


def result_error_text(msg) -> str:
    """One line describing why a run ended with an error (API status, error list, result text)."""
    parts = []
    status = getattr(msg, "api_error_status", None)
    if status:
        parts.append(f"api_status={status}")
    errors = getattr(msg, "errors", None)
    if errors:
        parts.append(f"errors={errors!r}")
    result = getattr(msg, "result", None)
    if result:
        parts.append(f"result={result!r}")
    reason = getattr(msg, "terminal_reason", None) or getattr(msg, "stop_reason", None)
    if reason:
        parts.append(f"reason={reason}")
    return (" ".join(parts) or f"subtype={getattr(msg, 'subtype', '?')}")[:500]


def _summarize(report: Path) -> str:
    if not report.exists():
        return ""
    text = report.read_text()[:8000]
    try:
        return llm.ask("Summarize this night shift report for the user in three or four spoken sentences: "
                       "what got done, what's waiting for them, and how to review it.\n\n" + text)
    except Exception:
        return text[:1500]


night = NightShift()


def announce(text: str, quiet: bool = False) -> None:
    """Speak (or, during quiet hours, just show and save for the morning briefing)."""
    if quiet:
        bus.announce(text, kind="quiet", speak=False)
        store.update(lambda d: d["state"].setdefault("quiet_announcements", []).append(text[:300]))
    else:
        bus.announce(text, kind="announce")


def publish_status() -> None:
    s = store.load()
    open_tasks = sum(t["status"] == "open" for t in s["night_tasks"])
    bus.panel("auto", {
        "night_active": night.active,
        "night_reason": night.reason if night.active else "",
        "open_tasks": open_tasks,
        "briefing": s["settings"]["briefing_time"] if s["settings"]["briefing_enabled"] else None,
        "routines": sum(r.get("enabled", True) for r in s["routines"]),
        "night_window": s["settings"]["night_window"],
    })
