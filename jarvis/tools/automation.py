"""Tools for managing Jarvis's automations by voice: routines, night shift, briefing, settings."""
import secrets
from datetime import datetime

from ..auto import store
from .registry import tool

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _status():
    from ..auto.nightshift import publish_status
    publish_status()


# ---------------------------------------------------------------- routines
@tool("Schedule a recurring routine Jarvis runs by itself and then speaks the result, e.g. "
      "'every weekday at 17:00, remind me to stretch' or 'Sundays at 19:00, look at my calendar and plan my week'.",
      {"days": {"type": "array", "items": {"type": "string", "enum": DAYS}, "description": "Days it runs"},
       "time": {"type": "string", "description": "24-hour local time, HH:MM"},
       "prompt": {"type": "string", "description": "What to do, as an instruction to yourself"}})
def add_routine(days: list, time: str, prompt: str) -> str:
    datetime.strptime(time, "%H:%M")
    rid = secrets.token_hex(3)
    store.update(lambda d: d["routines"].append(
        {"id": rid, "days": [x for x in DAYS if x in days], "time": time, "prompt": prompt, "enabled": True, "last_run": None}))
    _status()
    return f"Routine {rid} saved: {', '.join(days)} at {time}."


@tool("List scheduled routines.")
def list_routines() -> str:
    rs = store.load()["routines"]
    return "\n".join(f"[{r['id']}] {','.join(r['days'])} {r['time']}{'' if r.get('enabled', True) else ' (paused)'}: {r['prompt']}"
                     for r in rs) or "No routines."


@tool("Delete a routine by id (from list_routines).", {"id": {"type": "string"}})
def remove_routine(id: str) -> str:
    def fn(d):
        before = len(d["routines"])
        d["routines"] = [r for r in d["routines"] if r["id"] != id]
        return before != len(d["routines"])
    removed = store.update(fn)
    _status()
    return "Removed." if removed else "No such routine."


# ---------------------------------------------------------------- night shift
@tool("Queue a task for night shift: work Jarvis does on its own while the user is away "
      "(e.g. 'build the phone gateway web app', 'research the best way to cook a 5 lb chicken').",
      {"task": {"type": "string"}})
def add_night_task(task: str) -> str:
    tid = secrets.token_hex(3)
    store.update(lambda d: d["night_tasks"].append(
        {"id": tid, "task": task, "status": "open", "note": "", "added": datetime.now().isoformat(timespec="minutes")}))
    _status()
    return f"Queued for night shift ({tid})."


@tool("List night shift tasks and their status.")
def list_night_tasks() -> str:
    ts = store.load()["night_tasks"][-30:]
    return "\n".join(f"[{t['id']}] {t['status']}: {t['task']}" + (f" ({t['note']})" if t.get("note") else "") for t in ts) or "No tasks."


@tool("Update a night shift task's status: open, done, blocked, or cancelled.",
      {"id": {"type": "string"}, "status": {"type": "string", "enum": ["open", "done", "blocked", "cancelled"]},
       "note": {"type": "string", "description": "Short note on the outcome, or empty"}})
def update_night_task(id: str, status: str, note: str) -> str:
    def fn(d):
        for t in d["night_tasks"]:
            if t["id"] == id:
                t["status"], t["note"] = status, note
                return True
        return False
    ok = store.update(fn)
    _status()
    return "Updated." if ok else "No such task."


@tool("Start night shift now: Jarvis works on queued tasks and recent projects on its own, without asking "
      "for approval, in a sandboxed workspace, until the user comes back or says stop.")
def start_night_shift() -> str:
    from ..auto.nightshift import night
    return night.start("user asked")


@tool("Stop night shift; Jarvis wraps up and writes its report.")
def stop_night_shift() -> str:
    from ..auto.nightshift import night
    return night.stop("user asked")


@tool("Get the latest night shift report.")
def night_shift_report() -> str:
    path = store.state("night_report_path")
    if not path:
        return "There's no night shift report yet."
    try:
        with open(path) as f:
            return f.read()[:6000]
    except OSError:
        return "The report file is missing."


# ---------------------------------------------------------------- settings
@tool("View or change automation settings. Settings: briefing_enabled, briefing_time (HH:MM), alerts_enabled, "
      "alert_minutes, email_watch_enabled, email_interval_minutes, night_shift_enabled, night_window "
      "(HH:MM-HH:MM), away_minutes. Pass an empty setting to just list them.",
      {"setting": {"type": "string"}, "value": {"type": "string", "description": "New value, or empty"}})
def automation_settings(setting: str, value: str) -> str:
    if setting:
        current = store.settings()
        if setting not in current:
            return f"Unknown setting {setting}."
        old = current[setting]
        new = (value.lower() in ("true", "yes", "on", "1")) if isinstance(old, bool) else \
              int(value) if isinstance(old, int) else value
        if setting == "briefing_time":
            datetime.strptime(new, "%H:%M")
        if setting == "night_window":
            from ..auto.presence import parse_window
            parse_window(new)
        store.update(lambda d: d["settings"].__setitem__(setting, new))
        _status()
    return "\n".join(f"{k}: {v}" for k, v in store.settings().items())


@tool("Give the morning briefing right now (weather, calendar, reminders, email, night shift report, headlines).")
def briefing_now() -> str:
    from ..auto import jobs
    return jobs.gather()
