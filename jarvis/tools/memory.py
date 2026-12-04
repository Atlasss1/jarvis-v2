"""Long-term memory (facts about the user), notes, and macOS Reminders."""
import json
from datetime import datetime
from pathlib import Path

from .registry import as_str, osascript, tool

DATA = Path(__file__).resolve().parents[2] / "data"
MEM_FILE = DATA / "memory.json"


def load() -> dict:
    try:
        return json.loads(MEM_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"facts": [], "notes": []}


def _save(mem: dict) -> None:
    DATA.mkdir(exist_ok=True)
    MEM_FILE.write_text(json.dumps(mem, indent=2))


def facts_block() -> str:
    facts = load()["facts"]
    return "\n".join(f"- {f}" for f in facts) if facts else "(nothing yet)"


@tool("Save a lasting fact about the user or their preferences (name, home city, family, likes). "
      "Use whenever the user tells you something worth remembering.",
      {"fact": {"type": "string"}})
def remember(fact: str) -> str:
    mem = load()
    if fact not in mem["facts"]:
        mem["facts"].append(fact)
        _save(mem)
    return "Remembered."


@tool("Forget saved facts containing the given text.", {"text": {"type": "string"}})
def forget(text: str) -> str:
    mem = load()
    before = len(mem["facts"])
    mem["facts"] = [f for f in mem["facts"] if text.lower() not in f.lower()]
    _save(mem)
    return f"Forgot {before - len(mem['facts'])} fact(s)."


@tool("Add a note to the user's notebook.", {"text": {"type": "string"}})
def add_note(text: str) -> str:
    mem = load()
    mem["notes"].append({"text": text, "at": datetime.now().isoformat(timespec="minutes")})
    _save(mem)
    return f"Noted. ({len(mem['notes'])} notes total)"


@tool("List notes, optionally filtered by a search term (empty string for all).", {"search": {"type": "string"}})
def list_notes(search: str) -> str:
    notes = [n for n in load()["notes"] if search.lower() in n["text"].lower()]
    return "\n".join(f"[{i}] {n['at']}: {n['text']}" for i, n in enumerate(notes)) or "No notes."


@tool("Delete a note by its index from list_notes (unfiltered).", {"index": {"type": "integer"}})
def delete_note(index: int) -> str:
    mem = load()
    removed = mem["notes"].pop(index)
    _save(mem)
    return f"Deleted note: {removed['text']}"


@tool("Search notes from past conversations with the user (topics, decisions, pending items), newest first. "
      "The latest few are already in your instructions; use this for older ones. Empty search lists the latest.",
      {"search": {"type": "string"}})
def recall_conversations(search: str) -> str:
    from .. import convo_memory
    return convo_memory.search(search)


@tool("Create a reminder in the macOS Reminders app (syncs to iPhone). "
      "due is local time 'YYYY-MM-DD HH:MM', or empty for no due date.",
      {"title": {"type": "string"}, "due": {"type": "string"}})
def add_reminder(title: str, due: str) -> str:
    props = f"name:{as_str(title)}"
    pre = ""
    if due:
        dt = datetime.strptime(due, "%Y-%m-%d %H:%M")
        pre = _as_date("d", dt)
        props += ", due date:d"
    osascript(f'{pre}\ntell application "Reminders" to make new reminder with properties {{{props}}}')
    return f"Reminder set: {title}" + (f" at {due}" if due else "")


@tool("List incomplete reminders from the macOS Reminders app.")
def list_reminders() -> str:
    out = osascript('''
set out to ""
tell application "Reminders"
  repeat with r in (every reminder whose completed is false)
    set dd to ""
    try
      set dd to " (due " & ((due date of r) as string) & ")"
    end try
    set out to out & (name of r) & dd & linefeed
  end repeat
end tell
return out''')
    return out or "No open reminders."


def _as_date(var: str, dt: datetime) -> str:
    """AppleScript that builds a locale-independent date in variable `var`."""
    return (f"set {var} to current date\nset day of {var} to 1\nset year of {var} to {dt.year}\n"
            f"set month of {var} to {dt.month}\nset day of {var} to {dt.day}\n"
            f"set time of {var} to {dt.hour * 3600 + dt.minute * 60}")
