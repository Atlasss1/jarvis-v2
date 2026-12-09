"""ElevenLabs voice for Jarvis (Dec 9, 2026): voice MwOamgNkhLHYg982V5m3 with the eleven_flash_v2_5 model.

How it fits the speech pipeline (tts.py):
  tts.Speaker renders each sentence one ahead of playback and plays the finished file with afplay.
  ElevenRenderer is a drop-in renderer: it calls the *streaming* endpoint
  (POST /v1/text-to-speech/<voice>/stream, ~0.5 s to first audio with Flash v2.5), writes the raw
  PCM into a WAV as it arrives, and hands that WAV to the same player, cut-out checks and log.

Falling back to macOS `say` (automatic, per sentence, never silent):
  - no ELEVENLABS_API_KEY, or JARVIS_TTS_ENGINE=say               -> say, always
  - no network / DNS / timeout / 5xx / 429 (busy)                  -> say, and ElevenLabs rests for a minute
  - 401 quota_exceeded (out of credits) or the daily cap is hit    -> say until tomorrow
  - 401/403 bad key or missing permission                         -> say until Jarvis restarts
  A sentence that falls back is logged in data/speech.jsonl with "engine": "say" and "fallback": <reason>.

Credit usage is counted per day in data/elevenlabs_usage.json (characters sent, requests, fallbacks,
and the character cost ElevenLabs reports in its response headers when it does). Ask "how many
ElevenLabs credits did you use today?" -> the speech_report tool includes it.

Settings (.env):
  ELEVENLABS_API_KEY            the key (only needs text_to_speech; voices_read is NOT used or needed)
  JARVIS_TTS_ENGINE=eleven|say  default: eleven when a key is set
  JARVIS_VOICE_ID               default MwOamgNkhLHYg982V5m3
  JARVIS_ELEVEN_MODEL           default eleven_flash_v2_5
  JARVIS_ELEVEN_FORMAT          default pcm_22050 (pcm_16000 / pcm_22050 / pcm_24000)
  JARVIS_ELEVEN_DAILY_CHARS     optional cap; past it Jarvis uses say for the rest of the day (0 = no cap)
  JARVIS_VOICE_SPEED            optional 0.7-1.2 speaking speed
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Callable, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
USAGE_PATH = ROOT / "data" / "elevenlabs_usage.json"

DEFAULT_VOICE_ID = "MwOamgNkhLHYg982V5m3"
DEFAULT_MODEL = "eleven_flash_v2_5"
API = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream"
CONNECT_TIMEOUT_S = 4.0            # no answer this fast -> treat as offline and use say
COOLDOWN_S = {"network": 60.0, "busy": 20.0, "server": 30.0}
RATES = {"pcm_16000": 16000, "pcm_22050": 22050, "pcm_24000": 24000, "pcm_44100": 44100}


def api_key() -> str:
    return os.getenv("ELEVENLABS_API_KEY", "").strip()


def voice_id() -> str:
    return os.getenv("JARVIS_VOICE_ID", "").strip() or DEFAULT_VOICE_ID


def model_id() -> str:
    return os.getenv("JARVIS_ELEVEN_MODEL", "").strip() or DEFAULT_MODEL


def output_format() -> str:
    f = os.getenv("JARVIS_ELEVEN_FORMAT", "").strip().lower()
    return f if f in RATES else "pcm_22050"


def engine() -> str:
    """'eleven' or 'say'. ElevenLabs is the default whenever a key is configured."""
    e = os.getenv("JARVIS_TTS_ENGINE", "").strip().lower()
    if e in {"say", "macos", "off"}:
        return "say"
    return "eleven" if api_key() else "say"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


# ------------------------------------------------------------------ usage log
class Usage:
    """data/elevenlabs_usage.json: {"YYYY-MM-DD": {"chars", "requests", "fallbacks", "cost_chars", "by_reason"}}."""

    def __init__(self, path: Optional[Path] = None, today: Callable[[], str] = _today):
        self.path = Path(path or USAGE_PATH)
        self.today = today
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # keep ~120 days
            keep = dict(sorted(data.items())[-120:])
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(keep, indent=1, sort_keys=True))
            tmp.replace(self.path)
        except OSError:
            pass   # bookkeeping must never stop Jarvis talking

    def add(self, chars: int = 0, cost: Optional[int] = None, fallback: Optional[str] = None) -> dict:
        with self._lock:
            data = self._load()
            d = data.setdefault(self.today(), {"chars": 0, "requests": 0, "fallbacks": 0, "cost_chars": 0})
            if fallback:
                d["fallbacks"] = d.get("fallbacks", 0) + 1
                br = d.setdefault("by_reason", {})
                br[fallback] = br.get(fallback, 0) + 1
            else:
                d["requests"] = d.get("requests", 0) + 1
                d["chars"] = d.get("chars", 0) + chars
                d["cost_chars"] = d.get("cost_chars", 0) + (cost if cost is not None else chars)
            self._save(data)
            return dict(d)

    def day(self, date: Optional[str] = None) -> dict:
        return self._load().get(date or self.today(), {})

    def summary(self, days: int = 7) -> str:
        data = self._load()
        if not data:
            return "ElevenLabs: no usage logged yet."
        lines = []
        for date in sorted(data)[-days:]:
            d = data[date]
            fb = f", {d.get('fallbacks', 0)} sentences fell back to say" if d.get("fallbacks") else ""
            lines.append(f"- {date}: {d.get('cost_chars', d.get('chars', 0)):,} characters billed in "
                         f"{d.get('requests', 0)} requests{fb}")
        return "ElevenLabs usage (characters ≈ credits on Flash, which ElevenLabs bills at 0.5-1 credit/char):\n" + "\n".join(lines)


# ------------------------------------------------------------------ the renderer
def _classify(err: Exception) -> Tuple[str, str]:
    """(reason, how long to rest) for a failed request. how: 'cooldown' | 'today' | 'session'."""
    if isinstance(err, urllib.error.HTTPError):
        body = ""
        try:
            body = err.read().decode("utf-8", "replace")[:600]
        except Exception:
            pass
        status = ""
        try:
            status = (json.loads(body).get("detail") or {}).get("status", "") if body.startswith("{") else ""
        except (ValueError, AttributeError):
            status = ""
        low = (status + " " + body).lower()
        if "quota_exceeded" in low or "quota" in low and err.code in (401, 402, 429):
            return "quota_exceeded", "today"
        if err.code == 429:
            return "busy", "cooldown"
        if err.code in (401, 403):
            return f"auth_{err.code}" + (f"_{status}" if status else ""), "session"
        if err.code >= 500:
            return f"server_{err.code}", "cooldown"
        return f"http_{err.code}" + (f"_{status}" if status else ""), "cooldown"
    return "network", "cooldown"


def write_wav(path: Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm[: len(pcm) - (len(pcm) % 2)])


class ElevenRenderer:
    """Renderer for tts.Speaker: (text, i) -> (wav path, seconds, samples, meta).

    Falls back to `fallback` (a tts.SayRenderer) per sentence, and rests after failures so a dead
    network doesn't add a timeout to every sentence."""

    def __init__(self, fallback: Callable, folder: Path, *, key: Optional[str] = None,
                 voice: Optional[str] = None, model: Optional[str] = None, fmt: Optional[str] = None,
                 opener: Optional[Callable] = None, usage: Optional[Usage] = None,
                 clock: Callable[[], float] = time.monotonic, today: Callable[[], str] = _today,
                 daily_cap: Optional[int] = None):
        self.fallback = fallback
        self.folder = Path(folder)
        self.key = key if key is not None else api_key()
        self.voice = voice or voice_id()
        self.model = model or model_id()
        self.fmt = fmt or output_format()
        self.rate = RATES[self.fmt]
        self.opener = opener or (lambda req, timeout: urllib.request.urlopen(req, timeout=timeout))
        self.usage = usage or Usage(today=today)
        self.clock, self.today = clock, today
        if daily_cap is None:
            try:
                daily_cap = int(os.getenv("JARVIS_ELEVEN_DAILY_CHARS", "0") or 0)
            except ValueError:
                daily_cap = 0
        self.daily_cap = max(0, daily_cap)
        self.rest_until = 0.0            # monotonic time; cooldown after network/server errors
        self.rest_day: Optional[str] = None   # out of credits / over the cap: say until the date changes
        self.dead: Optional[str] = None  # bad key etc.: say until restart
        self.last_reason: Optional[str] = None
        self._lock = threading.Lock()
        try:
            self.speed = float(os.getenv("JARVIS_VOICE_SPEED", "") or 0) or None
        except ValueError:
            self.speed = None

    # -- state
    def available(self) -> Optional[str]:
        """None if ElevenLabs may be tried now, else the reason it's resting."""
        if not self.key:
            return "no_key"
        if self.dead:
            return self.dead
        if self.rest_day is not None:
            if self.rest_day == self.today():
                return self.last_reason or "resting_today"
            self.rest_day = None
        if self.clock() < self.rest_until:
            return (self.last_reason or "cooldown") + "_cooldown"
        if self.daily_cap:
            used = self.usage.day().get("chars", 0)
            if used >= self.daily_cap:
                return "daily_cap"
        return None

    def _rest(self, reason: str, how: str) -> None:
        with self._lock:
            self.last_reason = reason
            if how == "session":
                self.dead = reason
            elif how == "today":
                self.rest_day = self.today()
            else:
                key = "busy" if reason == "busy" else ("server" if reason.startswith("server") else "network")
                self.rest_until = self.clock() + COOLDOWN_S[key]

    # -- the request
    def request(self, text: str) -> urllib.request.Request:
        body = {"text": text, "model_id": self.model}
        if self.speed:
            body["voice_settings"] = {"speed": max(0.7, min(1.2, self.speed))}
        url = API.format(voice=self.voice) + f"?output_format={self.fmt}"
        return urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
            "xi-api-key": self.key, "Content-Type": "application/json", "Accept": "audio/pcm"})

    def _say(self, text: str, i: int, reason: str):
        self.usage.add(fallback=reason)
        res = self.fallback(text, i)
        path, secs, samples = res[:3]
        return path, secs, samples, {"engine": "say", "fallback": reason}

    def __call__(self, text: str, i: int):
        why = self.available()
        if why:
            return self._say(text, i, why)
        t0 = self.clock()
        first = None
        chunks = []
        try:
            resp = self.opener(self.request(text), CONNECT_TIMEOUT_S)
            try:
                cost = None
                headers = getattr(resp, "headers", None)
                if headers is not None:
                    for h in ("character-cost", "x-character-count"):
                        v = headers.get(h)
                        if v and str(v).strip().isdigit():
                            cost = int(str(v).strip())
                            break
                while True:
                    b = resp.read(8192)
                    if not b:
                        break
                    if first is None:
                        first = self.clock() - t0
                    chunks.append(b)
            finally:
                close = getattr(resp, "close", None)
                if close:
                    close()
        except Exception as e:  # noqa: BLE001 - any failure means "use say this time"
            reason, how = _classify(e)
            self._rest(reason, how)
            return self._say(text, i, reason)
        pcm = b"".join(chunks)
        if len(pcm) < self.rate * 2 * 0.05:          # under 50 ms of audio: something's wrong
            self._rest("empty_audio", "cooldown")
            return self._say(text, i, "empty_audio")
        path = self.folder / f"el{i % 4}.wav"
        try:
            write_wav(path, pcm, self.rate)
        except OSError:
            return self._say(text, i, "write_failed")
        import numpy as np
        x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
        secs = len(x) / self.rate
        self.usage.add(chars=len(text), cost=cost)
        self.last_reason = None
        return path, secs, x, {"engine": "eleven", "first_audio_s": round(first or 0.0, 3),
                               "render_s": round(self.clock() - t0, 3)}

