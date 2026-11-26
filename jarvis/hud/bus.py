"""Event bus between Jarvis and the HUD. Publishing is cheap and works whether or not the HUD is running."""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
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

    def message(self, role: str, text: str) -> None:
        m = {"role": role, "text": text, "ts": time.time()}
        self.messages.append(m)
        self._send({"type": "message", **m})

    def tool(self, name: str, args: dict) -> None:
        t = {"name": name, "args": args, "ts": time.time()}
        self.tools.append(t)
        self._send({"type": "tool", **t})

    def panel(self, name: str, data) -> None:
        self.panels[name] = data
        self._send({"type": "panel", "name": name, "data": data})

    # ----- subscribing (one per open browser tab) -----
    def subscribe(self) -> "queue.Queue[dict]":
        q: "queue.Queue[dict]" = queue.Queue(maxsize=500)
        q.put({"type": "snapshot", "state": self.state, "messages": list(self.messages),
               "tools": list(self.tools), "panels": dict(self.panels)})
        with self._lock:
            self._subs.append(q)
        return q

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


bus = Bus()
