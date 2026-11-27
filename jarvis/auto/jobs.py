"""Scheduled jobs: morning briefing, heads-up alerts, email watch, custom routines."""
from __future__ import annotations

import email
import os
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import List

from ..hud import bus
from ..hud import panels
from . import llm, presence, store

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _hhmm(s: str):
    h, m = s.split(":")
    return int(h), int(m)


def _at(day: datetime, hhmm: str) -> datetime:
    h, m = _hhmm(hhmm)
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


# ---------------------------------------------------------------- briefing
def briefing_due(now: datetime) -> bool:
    s = store.settings()
    if not s["briefing_enabled"] or store.state("briefing_date") == now.date().isoformat():
        return False
    return _at(now, s["briefing_time"]) <= now < now.replace(hour=12, minute=0) and presence.present(120)


def gather() -> str:
    parts = []
    for name, fn in [("Weather", panels.weather), ("Today's calendar", panels.calendar),
                     ("Open reminders", panels.reminders), ("Top headlines", panels.news)]:
        try:
            parts.append(f"{name}: {fn()}")
        except Exception as e:
            parts.append(f"{name}: unavailable ({e})")
    if gmail_ready():
        try:
            parts.append(f"Unread email: {unread_summary()}")
        except Exception as e:
            parts.append(f"Unread email: unavailable ({e})")
    report = store.state("night_report_unread")
    if report:
        parts.append(f"Night shift report (what Jarvis did while the user was away):\n{report}")
    quiet = store.state("quiet_announcements") or []
    if quiet:
        parts.append("Things that came up overnight: " + " | ".join(quiet))
    return "\n\n".join(parts)


def run_briefing(now: datetime) -> str:
    text = llm.ask(
        f"It's {now:%A %B %-d, %-I:%M %p}. Write the user's morning briefing, about 30 to 45 seconds "
        "spoken. Open with a short good morning, then weather, what's on today, anything due, notable "
        "email, a night shift summary if there is one, and one or two headlines. Skip anything empty. "
        f"Here's the data:\n\n{gather()}")
    store.update(lambda d: d["state"].update(briefing_date=now.date().isoformat(),
                                             night_report_unread=None, quiet_announcements=[]))
    return text


# ---------------------------------------------------------------- heads-up alerts
_events_cache = {"at": 0.0, "events": [], "reminders": []}


def check_alerts(now: datetime) -> List[str]:
    s = store.settings()
    if not s["alerts_enabled"]:
        return []
    if now.timestamp() - _events_cache["at"] > 600:  # Calendar and Reminders are slow to ask; refresh every 10 min
        _events_cache["at"] = now.timestamp()
        try:
            _events_cache["events"] = panels.calendar()
        except Exception:
            pass
        try:
            _events_cache["reminders"] = panels.reminders()
        except Exception:
            pass
    alerted = set(store.state("alerted", []))
    out, lead = [], timedelta(minutes=s["alert_minutes"])
    for e in _events_cache["events"]:
        start = datetime.fromisoformat(e["start"])
        key = f"event:{e['start']}:{e['title']}"
        if start.time().isoformat() == "00:00:00" or key in alerted:
            continue  # all-day events go in the briefing instead
        if now <= start <= now + lead:
            mins = max(1, round((start - now).total_seconds() / 60))
            out.append(f"Heads up: {e['title']} starts in {mins} minute{'s' if mins != 1 else ''}.")
            alerted.add(key)
    for r in _events_cache["reminders"]:
        if not r.get("due"):
            continue
        due = datetime.fromisoformat(r["due"])
        key = f"reminder:{r['due']}:{r['title']}"
        if key not in alerted and due <= now <= due + timedelta(minutes=30):
            out.append(f"Reminder: {r['title']}.")
            alerted.add(key)
    if out:
        store.set_state("alerted", sorted(alerted)[-200:])
    return out


# ---------------------------------------------------------------- email watch
def gmail_ready() -> bool:
    return bool(os.getenv("GMAIL_ADDRESS") and os.getenv("GMAIL_APP_PASSWORD"))


def unread_summary() -> str:
    from ..tools import mail
    return mail.list_emails(True, 10)


def check_email() -> List[str]:
    """Announce new mail that looks important. The first run only records where the inbox is."""
    from ..tools import mail
    m = mail._conn()
    try:
        m.select("INBOX", readonly=True)
        _, data = m.uid("search", None, "ALL")
        uids = [int(u) for u in data[0].split()]
        last = store.state("email_last_uid")
        if not uids:
            return []
        if last is None:
            store.set_state("email_last_uid", uids[-1])
            return []
        new = [u for u in uids if u > last][-15:]
        if not new:
            return []
        items = []
        for uid in new:
            _, d = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            msg = email.message_from_bytes(d[0][1], policy=email.policy.default)
            name, addr = parseaddr(str(msg["From"]))
            items.append(f"id={uid} | from {name or addr} <{addr}> | subject: {msg['Subject']} | "
                         f"{mail._body(msg)[:400]}")
        store.set_state("email_last_uid", new[-1])
    finally:
        m.logout()
    verdict = llm.ask(
        "These emails just arrived. Which ones are worth interrupting the user for right now? "
        "Important means a real person writing to them personally, something time-sensitive, money or "
        "account security, or family. Newsletters, promotions, and automated notifications are not. "
        "For each important one, write one short spoken sentence on its own line, like "
        "'New email from Sam about Friday's dinner, asking if seven works.' If none are important, reply NONE.\n\n"
        + "\n".join(items))
    return [] if verdict.strip().upper().startswith("NONE") else [line.strip() for line in verdict.splitlines() if line.strip()]


# ---------------------------------------------------------------- custom routines
def due_routines(now: datetime) -> List[dict]:
    today, day = now.date().isoformat(), DAYS[now.weekday()]
    out = []
    for r in store.load()["routines"]:
        if not r.get("enabled", True) or r.get("last_run") == today or day not in r["days"]:
            continue
        at = _at(now, r["time"])
        if at <= now < at + timedelta(hours=2):  # skip if Jarvis was off for long after it was due
            out.append(r)
    return out


def run_routine(r: dict, now: datetime) -> str:
    def mark(d):
        for x in d["routines"]:
            if x["id"] == r["id"]:
                x["last_run"] = now.date().isoformat()
    store.update(mark)
    return llm.ask(
        f"It's {now:%A %B %-d, %-I:%M %p}. This is a scheduled routine the user set up: \"{r['prompt']}\". "
        "Do it now with your tools if needed, then say the result to the user in a few spoken sentences.",
        tools=llm.SAFE_TOOLS, web=True, effort="medium")


import email.policy  # noqa: E402
