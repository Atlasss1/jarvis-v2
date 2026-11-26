"""Info lookups: weather via Open-Meteo (no API key). Web search is a Claude server tool (brain.py)."""
import json
import urllib.parse
import urllib.request

from .registry import tool

_CODES = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "rain showers", 81: "heavy showers", 82: "violent showers", 85: "snow showers",
    86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm",
}


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-assistant/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def geocode(location: str):
    """Find a place. 'Cortez, Colorado' prefers a Cortez whose state/country matches 'Colorado'."""
    name, _, region = (p.strip() for p in location.partition(","))
    q = urllib.parse.urlencode({"name": name, "count": 10})
    results = _get(f"https://geocoding-api.open-meteo.com/v1/search?{q}").get("results") or []
    if region:
        r = region.lower()
        for g in results:
            if r in (g.get("admin1", "") + " " + g.get("country", "") + " " + g.get("country_code", "")).lower():
                return g
    return results[0] if results else None


@tool("Current weather and a 3-day forecast for a place.",
      {"location": {"type": "string", "description": "City name, e.g. 'Denver' or 'Paris, France'"},
       "units": {"type": "string", "enum": ["fahrenheit", "celsius"]}})
def get_weather(location: str, units: str) -> str:
    g = geocode(location)
    if not g:
        return f"Couldn't find a place called {location}."
    params = urllib.parse.urlencode({
        "latitude": g["latitude"], "longitude": g["longitude"], "timezone": "auto",
        "temperature_unit": units, "wind_speed_unit": "mph" if units == "fahrenheit" else "kmh",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "forecast_days": 3,
    })
    w = _get(f"https://api.open-meteo.com/v1/forecast?{params}")
    c, d = w["current"], w["daily"]
    lines = [f"{g['name']}, {g.get('admin1', '')} {g.get('country', '')}".strip(),
             f"Now: {c['temperature_2m']}° (feels {c['apparent_temperature']}°), "
             f"{_CODES.get(c['weather_code'], 'unknown')}, wind {c['wind_speed_10m']}, humidity {c['relative_humidity_2m']}%"]
    for i, day in enumerate(d["time"]):
        lines.append(f"{day}: {_CODES.get(d['weather_code'][i], '?')}, high {d['temperature_2m_max'][i]}°, "
                     f"low {d['temperature_2m_min'][i]}°, rain chance {d['precipitation_probability_max'][i]}%")
    return "\n".join(lines)
