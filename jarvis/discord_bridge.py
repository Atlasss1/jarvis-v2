"""Discord bridge: talk to Jarvis from your phone.

A small Discord bot runs inside Jarvis (its own thread). It answers ONLY the owner (DISCORD_OWNER_ID),
in a direct message or in one private channel (DISCORD_CHANNEL_ID, optional), and ignores everyone and
everything else. Messages go to the same brain and tools as voice; replies come back as text.

Approvals: when a request that came from Discord wants to run a shell command, an AppleScript, screen
actions or add a calendar event, the approval is asked in Discord (Approve / Decline buttons, or reply
yes / no). Nobody at the Mac can answer it by voice or on the HUD, it is never auto-approved (screen
control's auto-approve is off for Discord requests), and no answer within the timeout counts as no.

Proactive messages: what Jarvis announces on its own (night shift done, routines, alerts) is also sent
to you as a DM while you're away from the Mac (or always / never: JARVIS_DISCORD_NOTIFY).

Settings (.env):
  DISCORD_BOT_TOKEN       the bot's token (developer portal > Bot > Reset Token)
  DISCORD_OWNER_ID        your Discord user ID (the only person it answers)
  DISCORD_CHANNEL_ID      optional: one private server channel it also answers in (DMs always work)
  JARVIS_DISCORD          on (default when a token is set) / off
  JARVIS_DISCORD_NOTIFY   away (default) / always / off: when announcements are DMed to you
  JARVIS_DISCORD_AWAY_SECONDS   300: Mac idle this long counts as away
  JARVIS_DISCORD_APPROVAL_SECONDS 300: an approval with no answer by then is declined
  JARVIS_DISCORD_CAMERA   off (default): the webcam tool refuses requests that come from Discord

Without a token, or without discord.py installed, Jarvis starts normally and just says why Discord is off.
Setup steps: docs/GUIDE.md > Discord.
"""
from __future__ import annotations

import asyncio
import os
import queue
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from . import approval

LIMIT = 1900            # Discord allows 2000 characters per message; leave room
RECENT_REMOTE = 1800    # you messaged from Discord this recently: you're away, so announcements go there too
MIN_BACKOFF, MAX_BACKOFF = 5, 300


def _on(value: str, default: bool) -> bool:
    v = (value or "").strip().lower()
    if not v:
        return default
    return v not in {"off", "0", "false", "no"}


@dataclass
class Config:
    token: str
    owner_id: int
    channel_id: Optional[int] = None
    notify: str = "away"            # away | always | off
    away_seconds: float = 300.0
    approval_seconds: float = 300.0
    camera: bool = False

    def __repr__(self) -> str:      # never print the token
        return (f"Config(owner_id={self.owner_id}, channel_id={self.channel_id}, notify={self.notify!r}, "
                f"away_seconds={self.away_seconds}, approval_seconds={self.approval_seconds}, camera={self.camera})")


def load_config(env=None) -> Tuple[Optional[Config], str]:
    """(Config, "") or (None, why Discord is off). `why` is "" when nothing Discord-related is set at all,
    so people who don't use Discord never see a message about it."""
    env = os.environ if env is None else env
    token = (env.get("DISCORD_BOT_TOKEN") or "").strip()
    owner = (env.get("DISCORD_OWNER_ID") or "").strip()
    channel = (env.get("DISCORD_CHANNEL_ID") or "").strip()
    if not _on(env.get("JARVIS_DISCORD", ""), True):
        return None, "Discord is turned off (JARVIS_DISCORD=off)."
    if not token and not owner:
        return None, ""
    if not token:
        return None, "Discord is off: DISCORD_BOT_TOKEN is missing from .env."
    if not owner.isdigit():
        return None, "Discord is off: DISCORD_OWNER_ID must be your numeric Discord user ID (see docs/GUIDE.md > Discord)."
    if channel and not channel.isdigit():
        return None, "Discord is off: DISCORD_CHANNEL_ID must be a numeric channel ID (or leave it out)."
    notify = (env.get("JARVIS_DISCORD_NOTIFY") or "away").strip().lower()
    if notify not in {"away", "always", "off"}:
        notify = "away"

    def num(name, default):
        try:
            return max(10.0, float(env.get(name) or default))
        except ValueError:
            return float(default)

    return Config(token=token, owner_id=int(owner), channel_id=int(channel) if channel else None, notify=notify,
                  away_seconds=num("JARVIS_DISCORD_AWAY_SECONDS", 300),
                  approval_seconds=num("JARVIS_DISCORD_APPROVAL_SECONDS", 300),
                  camera=_on(env.get("JARVIS_DISCORD_CAMERA", ""), False)), ""


# ----------------------------------------------------------------- pure rules (unit-tested)

def allowed(cfg: Config, author_id: int, is_bot: bool, is_dm: bool, channel_id: Optional[int]) -> bool:
    """Only the owner, only in a DM or the one configured channel. Bots (including itself) never."""
    if is_bot or author_id != cfg.owner_id:
        return False
    return is_dm or (cfg.channel_id is not None and channel_id == cfg.channel_id)


def chunks(text: str, limit: int = LIMIT) -> List[str]:
    """Split a long reply into Discord-sized messages, at paragraph, line or word breaks when possible."""
    text = (text or "").strip()
    out: List[str] = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        out.append(text)
    return out


def should_notify(cfg: Config, idle_seconds: float, last_remote: float, now: float) -> bool:
    """Send an announcement to Discord? 'away': the Mac has been idle a while, or you've been
    messaging from Discord recently (so you're not at the Mac)."""
    if cfg.notify == "off":
        return False
    if cfg.notify == "always":
        return True
    return idle_seconds >= cfg.away_seconds or (last_remote > 0 and now - last_remote < RECENT_REMOTE)


def approval_text(question: str, seconds: float) -> str:
    q = question.strip().replace("```", "'''")
    if len(q) > 1500:
        q = q[:1500] + "\n…"
    mins = max(1, round(seconds / 60))
    return (f"⚠️ **Approval needed**\n```\n{q}\n```\nTap **Approve** or **Decline**, or reply yes / no. "
            f"No answer in {mins} minute{'s' * (mins != 1)} counts as no.")


class Pending:
    """One approval waiting in Discord."""

    def __init__(self, question: str):
        self.id = secrets.token_hex(4)
        self.question = question
        self.event = threading.Event()
        self.answer: Optional[bool] = None
        self.message = None   # the Discord message with the buttons


# ----------------------------------------------------------------- the bridge

class Bridge:
    def __init__(self, cfg: Config, discord_module, log: Callable[[str], None] = print,
                 idle_seconds: Callable[[], float] = lambda: 0.0):
        self.cfg = cfg
        self.d = discord_module
        self.log = log
        self.idle_seconds = idle_seconds
        self.inbox: "queue.Queue[Optional[dict]]" = queue.Queue()
        self.handler: Callable[[str], str] = lambda text: ""
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.client = None
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.last_remote = 0.0
        self._lock = threading.Lock()
        self._pending: Optional[Pending] = None
        self._threads: List[threading.Thread] = []

    # ---- lifecycle
    def start(self, handler: Callable[[str], str]) -> "Bridge":
        self.handler = handler
        for target, name in ((self._run_client, "discord-client"), (self._work, "discord-worker")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        self.stopped.set()
        self.inbox.put(None)
        if self.loop and self.client:
            try:
                asyncio.run_coroutine_threadsafe(self.client.close(), self.loop).result(timeout=5)
            except Exception:
                pass

    def connected(self) -> bool:
        return self.ready.is_set() and not self.stopped.is_set()

    def _make_client(self):
        d = self.d
        intents = d.Intents.default()
        intents.message_content = True   # needs "Message Content Intent" on in the developer portal
        client = d.Client(intents=intents)

        async def on_ready():
            self.ready.set()
            self.log(f"Discord connected as {client.user}; answering only user {self.cfg.owner_id}.")

        async def on_disconnect():
            self.ready.clear()

        async def on_resumed():
            self.ready.set()

        async def on_message(message):
            await self._on_message(message)

        for fn in (on_ready, on_disconnect, on_resumed, on_message):
            client.event(fn)
        return client

    def _run_client(self) -> None:
        """Connect and stay connected. discord.py reconnects by itself after network drops; if the whole
        client dies anyway, start a fresh one with backoff. A rejected token or a missing intent stops for
        good (with a message saying what to fix) instead of hammering Discord."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self._connect_loop()
        finally:
            self.ready.clear()
            try:
                self.loop.close()
            except Exception:
                pass

    def _connect_loop(self) -> None:
        backoff = MIN_BACKOFF
        while not self.stopped.is_set():
            self.client = client = self._make_client()
            started = time.time()
            try:
                self.loop.run_until_complete(client.start(self.cfg.token, reconnect=True))
                if self.stopped.is_set():
                    return
                self.log("Discord connection closed; reconnecting.")
            except self.d.LoginFailure:
                self.log("Discord rejected the bot token. Reset it in the developer portal (Bot > Reset Token), "
                         "put it in .env as DISCORD_BOT_TOKEN, and restart Jarvis. Discord is off until then.")
                return
            except getattr(self.d, "PrivilegedIntentsRequired", ()) or ():
                self.log("Discord needs the Message Content intent: developer portal > your app > Bot > "
                         "Privileged Gateway Intents > Message Content Intent > on, then restart Jarvis.")
                return
            except Exception as e:  # network down, Discord outage...
                if self.stopped.is_set():
                    return
                self.log(f"Discord connection failed ({type(e).__name__}: {str(e)[:120]}); retrying in {backoff} s.")
            finally:
                self.ready.clear()
                try:
                    if not client.is_closed():
                        self.loop.run_until_complete(client.close())
                except Exception:
                    pass
            if time.time() - started > 600:
                backoff = MIN_BACKOFF     # it was up for a while: this is a fresh problem
            if self.stopped.wait(backoff):
                return
            backoff = min(backoff * 2, MAX_BACKOFF)

    # ---- incoming
    async def _on_message(self, message) -> None:
        author = message.author
        is_dm = getattr(message, "guild", None) is None
        channel = message.channel
        if self.client is not None and getattr(self.client, "user", None) is not None and author.id == self.client.user.id:
            return
        if not allowed(self.cfg, author.id, bool(getattr(author, "bot", False)), is_dm, getattr(channel, "id", None)):
            return
        text = (message.content or "").strip()
        if not text:
            await self._safe(channel.send("I can only read text messages for now."))
            return
        self.last_remote = time.time()
        p = self._pending
        if p is not None:
            ok = approval.parse_answer(text)
            if ok is not None:
                if self.resolve(p, ok):
                    await self._safe(message.add_reaction("✅" if ok else "❌"))
                    await self._close_buttons(p, "✅ Approved" if ok else "❌ Declined")
                return
            await self._safe(channel.send("Answer the approval above first (yes or no); I'll get to this after."))
        self.inbox.put({"text": text, "channel": channel})
        await self._safe(message.add_reaction("👀"))

    async def _safe(self, coro):
        try:
            return await coro
        except Exception as e:
            self.log(f"Discord: {type(e).__name__}: {str(e)[:120]}")
            return None

    def _work(self) -> None:
        """One message at a time, through the same brain as voice (main.py serializes the two)."""
        while True:
            item = self.inbox.get()
            if item is None or self.stopped.is_set():
                return
            try:
                reply = self.handler(item["text"])
            except Exception as e:
                reply = f"Something went wrong on my end ({type(e).__name__}). Details are in the terminal."
                self.log(f"Discord request failed: {e}")
            if reply:
                self.send(reply, channel=item.get("channel"))

    # ---- outgoing (safe to call from any thread)
    def _call(self, coro, timeout: float = 20, wait: bool = True):
        if not self.loop or not self.connected():
            coro.close()
            return None
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            if not wait:
                return fut       # fire and forget (announcements must not hold up the scheduler)
            return fut.result(timeout=timeout)
        except Exception as e:
            self.log(f"Discord: couldn't send ({type(e).__name__}: {str(e)[:120]})")
            return None

    async def _dm_channel(self):
        # proactive messages and approvals without a channel go to your DMs (they notify your phone)
        user = self.client.get_user(self.cfg.owner_id) or await self.client.fetch_user(self.cfg.owner_id)
        return user.dm_channel or await user.create_dm()

    async def _send(self, text: str, channel=None, view=None):
        ch = channel or await self._dm_channel()
        last = None
        parts = chunks(text) or ["(empty)"]
        for i, part in enumerate(parts):
            if view is not None and i == len(parts) - 1:
                last = await ch.send(part, view=view)
            else:
                last = await ch.send(part)
        return last

    def send(self, text: str, channel=None, wait: bool = True) -> bool:
        """Send text to a channel (default: your DMs). False if Discord isn't connected."""
        return self._call(self._send(text, channel), wait=wait) is not None

    def notify(self, text: str, kind: str = "") -> bool:
        """An announcement Jarvis made on its own: DM it if you're away (see should_notify)."""
        if not text or not should_notify(self.cfg, self.idle_seconds(), self.last_remote, time.time()):
            return False
        return self.send(("🌙 " if kind == "quiet" else "🔔 ") + text, wait=False)

    # ---- approvals
    def resolve(self, p: Pending, ok: bool) -> bool:
        """Record the owner's answer (button or reply). Only the first answer counts."""
        with self._lock:
            if p.answer is not None:
                return False
            p.answer = bool(ok)
            if self._pending is p:
                self._pending = None
        p.event.set()
        return True

    async def _close_buttons(self, p: Pending, outcome: str) -> None:
        if p.message is not None:
            await self._safe(p.message.edit(content=approval_text(p.question, self.cfg.approval_seconds).split("\nTap")[0]
                                            + f"\n{outcome}", view=None))

    def _view(self, p: Pending):
        ui = self.d.ui
        view = ui.View(timeout=self.cfg.approval_seconds + 60)

        def button(label, style, ok):
            b = ui.Button(label=label, style=style, custom_id=f"jarvis-{p.id}-{'yes' if ok else 'no'}")

            async def clicked(interaction):
                if interaction.user.id != self.cfg.owner_id:
                    await self._safe(interaction.response.send_message("Only Jarvis's owner can answer this.", ephemeral=True))
                    return
                if not self.resolve(p, ok):
                    await self._safe(interaction.response.send_message("That was already answered.", ephemeral=True))
                    return
                outcome = "✅ Approved" if ok else "❌ Declined"
                base = approval_text(p.question, self.cfg.approval_seconds).split("\nTap")[0]
                await self._safe(interaction.response.edit_message(content=f"{base}\n{outcome}", view=None))

            b.callback = clicked
            view.add_item(b)

        button("Approve", self.d.ButtonStyle.success, True)
        button("Decline", self.d.ButtonStyle.danger, False)
        return view

    async def _post_approval(self, p: Pending, channel=None):
        # discord.py's View needs the running event loop, so it's built here, on the bridge's loop
        return await self._send(approval_text(p.question, self.cfg.approval_seconds), channel, view=self._view(p))

    def confirm(self, question: str, channel=None) -> bool:
        """Ask the owner in Discord and wait. True ONLY for an explicit Approve / yes from the owner;
        Decline, no, a timeout, or Discord being down all return False."""
        if not self.connected():
            self.log("Discord isn't connected, so the approval was declined.")
            return False
        p = Pending(question)
        with self._lock:
            old, self._pending = self._pending, p
        if old is not None:
            self.resolve(old, False)
        p.message = self._call(self._post_approval(p, channel))
        if p.message is None:
            self.resolve(p, False)
            return False
        if not p.event.wait(self.cfg.approval_seconds):
            if self.resolve(p, False):
                self._call(self._close_buttons(p, "⌛ No answer, so I didn't do it."))
        return p.answer is True


# ----------------------------------------------------------------- approvals for the current turn

def confirm_for_turn(question: str, spoken: str, local: Callable[[str, str], bool],
                     bridge: Optional["Bridge"]) -> bool:
    """The approval rule main.py installs: a request that came from Discord is approved in Discord by
    the owner, or not at all (no bridge, not connected, no answer: False). The local prompt (voice,
    terminal, HUD) is never consulted for it. Requests made at the Mac are asked at the Mac as before."""
    from .tools.registry import remote_turn
    if remote_turn() == "discord":
        return bool(bridge is not None and bridge.confirm(question) is True)
    return local(question, spoken)


# ----------------------------------------------------------------- starting it from main.py

_current: Optional[Bridge] = None


def current() -> Optional[Bridge]:
    return _current


def start_from_env(handler: Callable[[str], str], log: Callable[[str], None] = print,
                   idle_seconds: Callable[[], float] = lambda: 0.0, env=None) -> Optional[Bridge]:
    """Start the bridge if Discord is configured. Never raises: Jarvis must start without Discord."""
    global _current
    try:
        cfg, why = load_config(env)
        if cfg is None:
            if why:
                log(why)
            return None
        try:
            import discord  # noqa: F401  (pip install discord.py; listed in requirements.txt)
        except ImportError:
            log("Discord is configured but discord.py isn't installed. Run:  ~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt")
            return None
        _current = Bridge(cfg, discord, log=log, idle_seconds=idle_seconds).start(handler)
        return _current
    except Exception as e:
        log(f"Discord bridge didn't start ({type(e).__name__}: {e}); Jarvis carries on without it.")
        return None
