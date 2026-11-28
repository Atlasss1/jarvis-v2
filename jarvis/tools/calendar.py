"""Calendar via the macOS Calendar app (shows any Google/iCloud calendars added in System Settings)."""
from datetime import datetime, timedelta

from .memory import _as_date
from .registry import as_str, confirm, osascript, tool


@tool("List calendar events from now through the next N days.",
      {"days": {"type": "integer", "description": "How many days ahead, 1 = rest of today+tomorrow morning"}})
def list_events(days: int) -> str:
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=max(1, days))
    script = f'''{_as_date("s", start)}
{_as_date("e", end)}
set out to ""
tell application "Calendar"
  repeat with c in calendars
    set cname to name of c
    repeat with ev in (every event of c whose start date ≥ s and start date < e)
      set out to out & ((start date of ev) as «class isot» as string) & " | " & (summary of ev) & " | " & cname & linefeed
    end repeat
  end repeat
end tell
return out'''
    raw = osascript(script, timeout=90)
    rows = sorted(line for line in raw.splitlines() if line.strip())
    return "\n".join(rows) or "No events in that range. (Note: repeating events may not appear.)"


@tool("Create a calendar event. Times are local 'YYYY-MM-DD HH:MM'. The user confirms first.",
      {"title": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
       "calendar": {"type": "string", "description": "Calendar name, or empty for the default one"}})
def create_event(title: str, start: str, end: str, calendar: str) -> str:
    s = datetime.strptime(start, "%Y-%m-%d %H:%M")
    e = datetime.strptime(end, "%Y-%m-%d %H:%M")
    if not confirm(f"Add event '{title}' {s:%a %b %d %H:%M}–{e:%H:%M}" + (f" to {calendar}" if calendar else "") + "?",
                   spoken=f"Shall I add {title} to your calendar, {s:%A %B} {s.day} at {s:%-I:%M %p}?"):
        return "The user declined."
    target = f"calendar {as_str(calendar)}" if calendar else "first calendar whose writable is true"
    osascript(f'''{_as_date("s", s)}
{_as_date("e", e)}
tell application "Calendar"
  tell {target}
    make new event with properties {{summary:{as_str(title)}, start date:s, end date:e}}
  end tell
end tell''')
    return f"Added '{title}'."
