"""Background refresh of the HUD's info panels: system, weather, calendar, reminders, music, news."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

from ..tools import calendar as cal_tool
from ..tools import info, memory
from ..tools.registry import osascript
from .bus import bus

NEWS_FEED = "https://feeds.npr.org/1001/rss.xml"


def _sh(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()


# ---------- system ----------
def system() -> dict:
    ncpu = os.cpu_count() or 1
    cpu = sum(float(x) for x in _sh("ps", "-A", "-o", "%cpu=").split() if x.replace(".", "", 1).isdigit())
    page = int(_sh("sysctl", "-n", "hw.pagesize") or 16384)
    total = int(_sh("sysctl", "-n", "hw.memsize") or 1)
    vm = {k.strip(): int(v.strip(" .")) for k, v in
          (line.split(":", 1) for line in _sh("vm_stat").splitlines()[1:] if ":" in line)}
    used = (vm.get("Pages active", 0) + vm.get("Pages wired down", 0)
            + vm.get("Pages occupied by compressor", 0)) * page
    disk = shutil.disk_usage("/")
    boot = int(re.search(r"sec = (\d+)", _sh("sysctl", "-n", "kern.boottime")).group(1))
    batt = _sh("pmset", "-g", "batt")
    m = re.search(r"(\d+)%;\s*([\w ]+);", batt)
    return {
        "cpu": round(min(100, cpu / ncpu), 1),
        "load": round(os.getloadavg()[0], 2),
        "mem": round(100 * used / total, 1), "mem_total_gb": round(total / 2**30),
        "disk": round(100 * disk.used / disk.total, 1), "disk_free_gb": round(disk.free / 2**30),
        "uptime_s": int(time.time() - boot),
        "battery": {"pct": int(m.group(1)), "state": m.group(2)} if m else None,
        "host": _sh("scutil", "--get", "ComputerName"),
    }


# ---------- weather ----------
def _city() -> str:
    if os.getenv("JARVIS_CITY"):
        return os.environ["JARVIS_CITY"]
    for fact in memory.load()["facts"]:
        m = re.search(r"lives in ([^.;]+)", fact, re.I)
        if m:
            return m.group(1).strip()
    return ""


def weather() -> dict:
    city = _city()
    if not city:
        return {"error": "Set JARVIS_CITY in .env, or tell Jarvis where you live."}
    units = os.getenv("JARVIS_UNITS", "fahrenheit")
    g = info.geocode(city)
    if not g:
        return {"error": f"Couldn't find {city}."}
    params = urllib.parse.urlencode({
        "latitude": g["latitude"], "longitude": g["longitude"], "timezone": "auto",
        "temperature_unit": units, "wind_speed_unit": "mph" if units == "fahrenheit" else "kmh",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "forecast_days": 4,
    })
    w = info._get(f"https://api.open-meteo.com/v1/forecast?{params}")
    c, d = w["current"], w["daily"]
    return {
        "place": f"{g['name']}, {g.get('admin1') or g.get('country', '')}",
        "unit": "°F" if units == "fahrenheit" else "°C",
        "temp": round(c["temperature_2m"]), "feels": round(c["apparent_temperature"]),
        "code": c["weather_code"], "desc": info._CODES.get(c["weather_code"], ""),
        "wind": round(c["wind_speed_10m"]), "humidity": c["relative_humidity_2m"], "is_day": c["is_day"],
        "sunrise": d["sunrise"][0][-5:], "sunset": d["sunset"][0][-5:],
        "days": [{"date": d["time"][i], "code": d["weather_code"][i], "desc": info._CODES.get(d["weather_code"][i], ""),
                  "hi": round(d["temperature_2m_max"][i]), "lo": round(d["temperature_2m_min"][i]),
                  "rain": d["precipitation_probability_max"][i]} for i in range(len(d["time"]))],
    }


# ---------- calendar & reminders ----------
def calendar() -> list:
    raw = cal_tool.list_events(1)
    out = []
    for line in raw.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) == 3 and parts[0][:4].isdigit():
            out.append({"start": parts[0], "title": parts[1], "calendar": parts[2]})
    today = datetime.now().strftime("%Y-%m-%d")
    return [e for e in out if e["start"].startswith(today)]


def reminders() -> list:
    raw = osascript('''
set out to ""
tell application "Reminders"
  repeat with r in (every reminder whose completed is false)
    set dd to ""
    try
      set dd to ((due date of r) as «class isot» as string)
    end try
    set out to out & (name of r) & "|" & dd & linefeed
  end repeat
end tell
return out''', timeout=60)
    items = []
    for line in raw.splitlines():
        if "|" in line:
            title, due = line.rsplit("|", 1)
            items.append({"title": title, "due": due or None})
    return sorted(items, key=lambda r: r["due"] or "9999")[:12]


# ---------- music ----------
def now_playing() -> dict:
    if subprocess.run(["pgrep", "-x", "Spotify"], capture_output=True).returncode != 0:
        return {"running": False}  # don't launch Spotify just to ask
    out = osascript('tell application "Spotify" to return (player state as string) & "|" & '
                    '(name of current track) & "|" & (artist of current track) & "|" & '
                    '(album of current track) & "|" & (player position as integer) & "|" & '
                    '((duration of current track) / 1000 as integer)', timeout=10)
    state, name, artist, album, pos, dur = out.split("|")
    return {"running": True, "state": state, "track": name, "artist": artist, "album": album,
            "position": int(pos), "duration": int(dur)}


# ---------- news ----------
def news() -> list:
    req = urllib.request.Request(NEWS_FEED, headers={"User-Agent": "jarvis-assistant/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        root = ET.fromstring(r.read())
    return [i.findtext("title") for i in root.findall("./channel/item")[:12]]


# ---------- scheduler ----------
JOBS = [  # (panel name, function, seconds between refreshes)
    ("system", system, 5),
    ("music", now_playing, 5),
    ("weather", weather, 900),
    ("news", news, 900),
    ("calendar", calendar, 600),
    ("reminders", reminders, 600),
]


def _loop() -> None:
    due = {name: 0.0 for name, _, _ in JOBS}
    while True:
        now = time.time()
        for name, fn, every in JOBS:
            if now >= due[name]:
                due[name] = now + every
                try:
                    bus.panel(name, fn())
                except Exception as e:  # a failing panel shows its error and backs off; the rest keep going
                    bus.panel(name, {"error": _friendly(e)})
                    due[name] = time.time() + max(every, 120)
        time.sleep(1)


def start() -> None:
    threading.Thread(target=_loop, name="hud-panels", daemon=True).start()


def refresh(name: str) -> None:
    """Refresh one panel right away (e.g. after Jarvis adds a reminder)."""
    for n, fn, _ in JOBS:
        if n == name:
            threading.Thread(target=lambda: _safe(n, fn), daemon=True).start()


def _safe(name, fn):
    try:
        bus.panel(name, fn())
    except Exception as e:
        bus.panel(name, {"error": _friendly(e)})


def _friendly(e: Exception) -> str:
    if isinstance(e, subprocess.TimeoutExpired):
        return "No answer from the app. Check System Settings › Privacy & Security › Automation."
    msg = str(e)
    if "-1743" in msg or "Not authorized" in msg:
        return "Not allowed yet. Approve Automation access in System Settings › Privacy & Security."
    return msg[:200]
