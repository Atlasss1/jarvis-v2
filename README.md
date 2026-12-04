# Jarvis

**A voice-first AI assistant for macOS that listens, thinks with Claude, acts through tools, and keeps working while you sleep.**

You talk; local Whisper transcribes; Claude (via the Claude Agent SDK) reasons and calls Jarvis's own tools to control the Mac, check your calendar, read mail, remember things, or look through the webcam; macOS speaks the reply. A full-screen dashboard shows what it's doing, and a sandboxed "night shift" picks up queued tasks while you're away and leaves a report for the morning.

> 📸 **Screenshots / demo:** _coming soon_. Add images to [`docs/screenshots/`](docs/screenshots/) and link them here, e.g.
> `![Dashboard](docs/screenshots/hud.png)` · `![Night shift report](docs/screenshots/report.png)`

---

## Highlights

- **Hands-free conversation.** Continuous listening with silence detection, or an optional "Hey Jarvis" wake word (openWakeWord). Press any key to switch to typing; Enter on an empty line switches back.
- **Knows when to stay quiet.** The microphone hears the whole room, so Jarvis judges whether speech was meant for him (vs. a TV, a phone call, someone else) and says nothing if it wasn't.
- **Tool use with human approval.** Shell commands, AppleScript and new calendar events require a yes/no. You can answer **by voice**, in the terminal, or on the dashboard; strict parsing means only a clear "yes" or "no" counts.
- **Real Mac integration.** Apps, volume, battery, Calendar, Reminders, notes, Gmail (read + drafts only, never sends), weather, web search, long-term memory of facts about you, and notes on recent conversations so a restart doesn't make it forget.
- **On-request vision.** "What do you see?" grabs a single webcam frame (PyAV/AVFoundation) and sends it to Claude. Off by default, rate-limited, never automatic.
- **Screen control with guardrails in code.** On request, Jarvis looks at the screen and clicks, scrolls and types through a small Swift/CGEvent helper, in batches you approve. Submit/send/buy clicks need a separate yes (it reads the real button name via the Accessibility API), password and payment fields are refused, terminals and System Settings are off limits, and grabbing the mouse stops it. Off by default.
- **Acoustic echo cancellation, from scratch.** A numpy AEC (GCC-PHAT delay estimation + partitioned-block frequency-domain adaptive filter + residual suppression) fed by a small Swift helper that taps all system audio via Core Audio, so Jarvis can hear you over music and ignores his own voice.
- **HUD dashboard.** A local, token-protected web dashboard with a reactive "arc reactor" visual, calendar, reminders, weather, system stats, now-playing, headlines and a live tool-use feed.
- **HUD visuals.** While it explains, Jarvis can bring up animated holographic panels over the reactor: diagrams (SVG or Mermaid), charts, images or 3D renders, and bullet cards. Scripted "sheets" pair each spoken line with its visual, so an explainer films in one take (`python -m jarvis.hud.present exo_explainer`).
- **Discord bridge.** Message Jarvis from your phone: same brain and tools, text replies. It answers only you (by user ID), and anything risky asks for your OK with Approve/Decline buttons in Discord, never automatically. While you're away, night shift results, routines and alerts arrive as DMs.
- **Automations.** Morning briefing, meeting/reminder heads-ups, an email watcher that only mentions important mail, and plain-English routines ("every weekday at 5pm remind me to stretch").
- **Night shift.** When you're away, Jarvis works through queued tasks autonomously, fenced in by Claude Code's sandbox: it can only write to its own workspace, edits its own code only in a separate clone on a dated branch, and can't send anything. You review and merge in the morning.

## Architecture

```
                ┌──────────────── main.py (loop) ────────────────┐
  mic ──► voice.py ──► (echo.py + aec.py) ──► Whisper ──► text ─┐ │
          silence detect / wake word                            │ │
                                                                ▼ │
                                   brain.py ── Claude Agent SDK (Claude Code)
                                        │        model + system prompt + memory facts
                                        │        in-process MCP server ──► tools/*
                                        ▼                                  mac · info · memory · calendar
  speaker ◄── macOS `say` ◄── reply ◄───┘                                  mail · vision · automation · extras
                                                                           (risky ones → approval.py: voice/terminal/HUD)
          hud/  bus (events) ─► server (127.0.0.1, SSE, per-run token) ─► static/index.html
          auto/ scheduler ─► jobs (briefing, alerts, email, routines)
                          └► nightshift (sandboxed agent, separate clone + branch, morning report)
                presence.py (keyboard/mouse idle time) decides when you're "away"
```

| Module | Role |
|---|---|
| `jarvis/main.py` | The listen → think → speak loop, input mode switching, approval prompts |
| `jarvis/voice.py` | Mic capture (sounddevice), silence detection, faster-whisper STT, `say` TTS, wake word |
| `jarvis/brain.py` | Claude Agent SDK client; Jarvis's tools served as an in-process MCP server; Claude Code's own file/shell tools and user settings switched off |
| `jarvis/tools/` | Each capability is a plain Python function with a `@tool(...)` decorator that registers its JSON schema |
| `jarvis/approval.py` | Voice yes/no parsing for approvals |
| `jarvis/aec.py`, `jarvis/echo.py`, `jarvis/native/jarvis_audio.swift` | Echo cancellation and the Core Audio system-audio tap |
| `jarvis/hud/` | Event bus, local HTTP/SSE server, dashboard panels and page |
| `jarvis/auto/` | Scheduler, automations, presence detection, night shift |
| `tests/` | Unit tests that run without a mic, camera or network |
| `scripts/` | Offline evaluation of the echo canceller |

**Design choices worth noting**
- *Least privilege for the model:* only web search/fetch plus Jarvis's own tools are enabled, `permission_mode="dontAsk"` refuses anything else, and anything with side effects goes through an explicit approval.
- *Local where it matters:* speech-to-text, wake word, echo cancellation and the dashboard all run on the Mac. Personal data (memory, notes, logs) lives in the git-ignored `data/` folder.
- *Autonomy with guardrails:* the night shift has no approvals, so the guardrails are structural (OS-level sandbox, write-allowlist, separate git clone, no send-capable tools) rather than prompt-based.

## Tech stack

Python 3.12 · [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview) · faster-whisper · openWakeWord · sounddevice · numpy · PyAV · Swift / Core Audio · AppleScript · vanilla HTML/JS (SSE) · unittest

## Getting started

Requirements: macOS 14.2+ (for echo cancellation; the rest works on older versions), Python 3.10+, a Claude subscription. Xcode command line tools only if you enable echo cancellation.

```bash
git clone https://github.com/Atlasss1/jarvis.git && cd jarvis
python3 -m venv .venv            # or: uv venv --python 3.12 .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env              # optional settings; never commit .env
.venv/bin/python -m jarvis --login   # sign in with your Claude subscription (once)
```

Run it:

```bash
.venv/bin/python -m jarvis           # talk; it keeps listening after each reply
.venv/bin/python -m jarvis --wake    # start each request with "Hey Jarvis"
.venv/bin/python -m jarvis --text    # typing only, no microphone
.venv/bin/python -m jarvis --hud     # add the full-screen dashboard (any mode)
```

macOS will ask your terminal for Microphone access, and later for Automation access (Calendar, Reminders, System Events) the first time Jarvis uses them.

Run the tests:

```bash
.venv/bin/python -m unittest discover -s tests
```

**Full documentation** (every setting, email/camera/echo-cancellation setup, automations, night shift details, start at login) is in **[docs/GUIDE.md](docs/GUIDE.md)**.

## Privacy & security

- No API keys are needed for Claude; it uses your subscription login. Optional keys (Gmail app password) go in `.env`, which is git-ignored.
- Memory, notes, conversation logs, the dashboard token and any test captures are stored in `data/` (git-ignored).
- The dashboard only listens on `127.0.0.1` and checks a per-run secret plus the Host header.
- Jarvis can draft email but cannot send it. The camera is off unless you enable it and only fires when asked.
- Screen control is off unless you enable it; each batch of clicks and keystrokes needs your approval, and it never types passwords or payment details (see the guide).
- The Discord bridge is off unless you add a bot token. It ignores everyone but your user ID, and approvals for requests sent from Discord can only be given in Discord, by you (see the guide).

## Status & limitations

A personal project, built for and tested on one Mac. Usage counts against your Claude plan's limits. Calendar listing via AppleScript can miss repeating events. Echo cancellation and screen control are experimental and off by default.

## License

[MIT](LICENSE)
