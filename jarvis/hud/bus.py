"""Event bus between Jarvis and the HUD. Publishing is cheap and works whether or not the HUD is running."""
from __future__ import annotations

import json
import queue
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Deque, Dict, List, Optional


class Bus:
    def __init__(self):
        self._lock = threading.Lock()
        self._subs: List["queue.Queue[dict]"] = []
        self.state = "starting"
        self.messages: Deque[dict] = deque(maxlen=60)
        self.tools: Deque[dict] = deque(maxlen=40)
        self.panels: Dict[str, object] = {}
        self.commands: "queue.Queue[str]" = queue.Queue()  # text typed into the HUD
        self.announcements: "queue.Queue[dict]" = queue.Queue()  # things Jarvis says on its own
        self.approval: Optional[dict] = None  # the approval request waiting for an answer, if any
        self._answers: Dict[str, bool] = {}
        self.screen: Optional[dict] = None  # set while screen control is in charge (banner + Stop on the HUD)
        self.current_visual: Optional[dict] = None  # the HUD visual on stage, if any (see hud/visuals.py)
        self._screen_stop = False
        self._announce_hooks: List = []  # e.g. the Discord bridge: DM announcements while you're away
        self._owner_hooks: List = []  # deliver a message straight to the owner (Discord DM), away or not

    # ----- publishing -----
    def _send(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:  # a stalled browser tab shouldn't slow Jarvis down
                pass

    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self._send({"type": "state", "state": state})

    def level(self, value: float) -> None:
        if self._subs:
            self._send({"type": "level", "v": round(min(1.0, max(0.0, value)), 3)})

    def message(self, role: str, text: str, kind: str = "") -> None:
        m = {"role": role, "text": text, "ts": time.time(), "kind": kind}
        self.messages.append(m)
        self._send({"type": "message", **m})
        _log(m)

    def tool(self, name: str, args: dict) -> None:
        t = {"name": name, "args": args, "ts": time.time()}
        self.tools.append(t)
        self._send({"type": "tool", **t})

    def panel(self, name: str, data) -> None:
        self.panels[name] = data
        self._send({"type": "panel", "name": name, "data": data})

    def stream(self, event: dict) -> None:
        """A live high-rate event (e.g. {"type": "emg", ...} 25x a second): sent to open pages only, never stored."""
        if self._subs:
            self._send(event)

    def visual(self, data: Optional[dict]) -> None:
        """Put a visual on the HUD's stage (None clears it). See hud/visuals.py for the shapes."""
        self.current_visual = data
        self._send({"type": "visual", "visual": data})

    # ----- announcements (briefings, alerts, routine results) -----
    def announce(self, text: str, kind: str = "note", speak: bool = True) -> None:
        """Queue something for Jarvis to say. It shows on the HUD now and is spoken at the next safe moment."""
        self.message("jarvis", text, kind=kind)
        if speak:
            self.announcements.put({"text": text, "kind": kind})
        for fn in list(self._announce_hooks):
            try:
                fn(text, kind)
            except Exception:  # a broken hook must never stop an announcement
                pass

    def on_announce(self, fn) -> None:
        """Call fn(text, kind) for every announcement (spoken or quiet)."""
        self._announce_hooks.append(fn)

    def message_owner(self, text: str) -> bool:
        """Send a message straight to the owner (e.g. a Discord DM), whether or not they're away.
        True if some hook delivered it. It also shows on the HUD. Used for things the user asked to be
        messaged about, like a night shift task's results."""
        self.message("jarvis", text, kind="owner_message")
        sent = False
        for fn in list(self._owner_hooks):
            try:
                sent = bool(fn(text)) or sent
            except Exception:  # a broken hook must never take Jarvis down
                pass
        return sent

    def on_owner_message(self, fn) -> None:
        """Call fn(text) -> bool for each message_owner()."""
        self._owner_hooks.append(fn)

    def has_announcement(self) -> bool:
        return not self.announcements.empty()

    def next_announcement(self) -> Optional[dict]:
        try:
            return self.announcements.get_nowait()
        except queue.Empty:
            return None

    # ----- approvals (answerable from the terminal or the HUD) -----
    def request_approval(self, question: str) -> str:
        aid = secrets.token_hex(6)
        self.approval = {"id": aid, "question": question}
        self._send({"type": "approval", **self.approval})
        return aid

    def answer(self, aid: str, ok: bool) -> bool:
        """Record an answer. Returns False if that request isn't the one waiting."""
        with self._lock:
            if not self.approval or self.approval["id"] != aid or aid in self._answers:
                return False
            self._answers[aid] = ok
            self.approval = None
        self._send({"type": "approval_done", "id": aid, "ok": ok})
        return True

    def answer_for(self, aid: str) -> Optional[bool]:
        return self._answers.get(aid)

    # ----- screen control (see tools/screen.py) -----
    def screen_status(self, active: bool, text: str = "") -> None:
        self.screen = {"active": True, "text": text} if active else None
        self._send({"type": "screen", "active": active, "text": text})

    def request_screen_stop(self) -> bool:
        """The HUD's Stop button. Returns False if screen control wasn't active."""
        self._screen_stop = True
        return self.screen is not None

    def screen_stop_requested(self) -> bool:
        return self._screen_stop

    def clear_screen_stop(self) -> None:
        self._screen_stop = False

    # ----- subscribing (one per open browser tab) -----
    def subscribe(self) -> "queue.Queue[dict]":
        q: "queue.Queue[dict]" = queue.Queue(maxsize=500)
        q.put({"type": "snapshot", "state": self.state, "messages": list(self.messages),
               "tools": list(self.tools), "panels": dict(self.panels), "approval": self.approval,
               "screen": self.screen, "visual": self.current_visual})
        with self._lock:
            self._subs.append(q)
        return q

    def has_viewers(self) -> bool:
        return bool(self._subs)

    def unsubscribe(self, q) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    # ----- commands from the HUD -----
    def has_command(self) -> bool:
        return not self.commands.empty()

    def next_command(self) -> Optional[str]:
        try:
            return self.commands.get_nowait()
        except queue.Empty:
            return None


LOG = Path(__file__).resolve().parents[2] / "data" / "conversation.jsonl"


def _log(m: dict) -> None:
    """Keep a running conversation log so night shift (and restarts) know what you've been working on."""
    try:
        LOG.parent.mkdir(exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps(m) + "\n")
    except OSError:
        pass


def recent_conversation(hours: float = 24, limit: int = 80) -> List[dict]:
    try:
        lines = LOG.read_text().splitlines()[-2000:]
    except FileNotFoundError:
        return []
    cutoff = time.time() - hours * 3600
    msgs = [json.loads(line) for line in lines if line.strip()]
    return [m for m in msgs if m.get("ts", 0) >= cutoff][-limit:]


bus = Bus()
