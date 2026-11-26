"""Timers, Spotify control, and news headlines."""
import subprocess
import urllib.request
import xml.etree.ElementTree as ET

from .registry import as_str, osascript, tool


@tool("Set a countdown timer. When it ends, the Mac shows a notification and plays a sound.",
      {"minutes": {"type": "number", "description": "Length in minutes, e.g. 5 or 0.5"},
       "label": {"type": "string", "description": "What the timer is for, or empty"}})
def set_timer(minutes: float, label: str) -> str:
    secs = max(1, int(round(minutes * 60)))
    name = label or "Timer"
    script = (f'display notification {as_str(name + " is done.")} with title "Jarvis" sound name "Glass"\n'
              f'say {as_str(name + " is done.")}')
    subprocess.Popen(["/bin/zsh", "-c", f"sleep {secs}; osascript -e {_q(script)}"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return f"{name} set for {minutes:g} minutes."


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


_FEEDS = {
    "top": "https://feeds.npr.org/1001/rss.xml",
    "world": "https://feeds.npr.org/1004/rss.xml",
    "us": "https://feeds.npr.org/1003/rss.xml",
    "business": "https://feeds.npr.org/1006/rss.xml",
    "technology": "https://feeds.npr.org/1019/rss.xml",
    "science": "https://feeds.npr.org/1007/rss.xml",
}


@tool("Latest news headlines from NPR.",
      {"topic": {"type": "string", "enum": list(_FEEDS)},
       "count": {"type": "integer", "description": "How many headlines, e.g. 5"}})
def news_headlines(topic: str, count: int) -> str:
    req = urllib.request.Request(_FEEDS.get(topic, _FEEDS["top"]), headers={"User-Agent": "jarvis-assistant/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        root = ET.fromstring(r.read())
    items = root.findall("./channel/item")[: max(1, min(count, 15))]
    return "\n".join(f"- {i.findtext('title')}: {(i.findtext('description') or '')[:200]}" for i in items) or "No headlines."


@tool("Control Spotify: play, pause, next, previous, now playing, play a Spotify URI, or search for a song/artist. "
      "Spotify can't auto-play a search by name, so play_search opens Spotify's search results; "
      "if you know the track's spotify: URI (e.g. from a web search), use play_uri to start it directly.",
      {"action": {"type": "string", "enum": ["play", "pause", "next", "previous", "now_playing", "play_search", "play_uri"]},
       "query": {"type": "string", "description": "Search text for play_search, a spotify: URI for play_uri, else empty"}})
def spotify(action: str, query: str) -> str:
    app = 'tell application "Spotify"'
    if action == "play":
        osascript(f"{app} to play"); return "Playing on Spotify."
    if action == "pause":
        osascript(f"{app} to pause"); return "Paused Spotify."
    if action == "next":
        osascript(f"{app} to next track"); return "Skipped."
    if action == "previous":
        osascript(f"{app} to previous track"); return "Went back."
    if action == "now_playing":
        try:
            return osascript(f'{app} to get name of current track & " by " & artist of current track')
        except Exception:
            return "Nothing is playing on Spotify."
    if action == "play_uri":
        uri = query.strip()
        if uri.startswith("https://open.spotify.com/"):
            uri = "spotify:" + uri.split("open.spotify.com/")[1].split("?")[0].replace("/", ":")
        osascript(f"{app} to play track {as_str(uri)}")
        return f"Playing {uri} on Spotify."
    import urllib.parse
    subprocess.run(["open", "spotify:search:" + urllib.parse.quote(query)], check=False)
    return f"Opened Spotify search for {query}; the user will need to pick a result."
