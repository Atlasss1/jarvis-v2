# Jarvis

A voice assistant for your Mac. You talk, local Whisper transcribes, Claude (Opus 5.5) thinks and uses tools, and macOS reads the reply aloud. It runs on your Claude subscription through the Claude Agent SDK, which drives a bundled copy of Claude Code.

## Setup

Needs Python 3.10+ (this setup uses Python 3.12 from [uv](https://docs.astral.sh/uv/)).

```bash
~/.local/bin/uv venv --python 3.12 .venv
~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env
.venv/bin/python -m jarvis --login     # sign in with your Claude subscription (once)
```

## Run

```bash
.venv/bin/python -m jarvis           # just talk; it keeps listening after each reply
.venv/bin/python -m jarvis --wake    # same, but start each request with "Hey Jarvis"
.venv/bin/python -m jarvis --text    # typing only, no microphone (add --mute for silence)
.venv/bin/python -m jarvis --hud     # also open the full-screen dashboard (works with any mode)
```

In voice mode Jarvis listens again on its own after every reply. **Press any key while it's listening** to turn listening off and type instead (the key you pressed becomes the first letter of your message). It stays in typing mode until you **press Enter on an empty line**, which turns listening back on.

Say "reset" to start a fresh conversation and "goodbye" to quit.

On first run, macOS will ask your terminal for **Microphone** access, and later for **Automation** access (Calendar, Reminders, System Events) when Jarvis first uses those apps. Approve them in the dialogs or under System Settings › Privacy & Security.

## Dashboard (`--hud`)

`--hud` starts a small local web server and opens the dashboard in your browser. Press **F** (or the corner button) for full screen and **/** to jump to the command box.

- **Center:** a reactor animation that changes with what Jarvis is doing (blue listening and reacting to your voice, amber thinking, green speaking), with the latest reply under it and a box to type commands.
- **Left:** weather, today's calendar, reminders. **Right:** the conversation and a feed of the tools Jarvis uses.
- **Bottom:** CPU, memory, disk and load; Spotify's now playing; NPR headlines.

Weather uses `JARVIS_CITY` from `.env`, or else where you've told Jarvis you live. The first time the dashboard reads Calendar, Reminders or Spotify, macOS asks for permission. Commands typed into the dashboard run right away while Jarvis is listening; if you've switched to typing in the terminal, they wait until you send your next terminal message.

The server only listens on your Mac, and each run uses a fresh secret key built into the page, so other websites can't read the dashboard or send Jarvis commands.

## What it can do

| Area | Tools |
|---|---|
| Mac control | open, quit apps · open URLs · volume/mute · battery and running apps · shell commands and AppleScript (**you approve each one** in the terminal) |
| Info | weather (Open-Meteo, no key) · web search (Claude's built-in search) |
| Memory | remembers facts about you across sessions (`data/memory.json`) · notes · macOS Reminders |
| Calendar | lists and adds events through the Calendar app (add your Google/iCloud account in System Settings › Internet Accounts). Adding an event asks first. |
| Email | lists and reads Gmail, saves **drafts** you review and send yourself. Jarvis can't send email. |

### Email setup (optional)

1. Turn on 2-Step Verification for your Google account.
2. Create an app password at myaccount.google.com/apppasswords.
3. Put `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` in `.env`.

## Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `JARVIS_MODEL` | `claude-opus-5-5` | |
| `JARVIS_EFFORT` | `low` | `medium`/`high` think harder but answer slower |
| `JARVIS_VOICE` | `Daniel` | any voice from `say -v '?'`; download nicer ones in System Settings › Accessibility › Spoken Content |
| `JARVIS_WHISPER` | `base.en` | `tiny.en` is faster, `small.en` more accurate |
| `JARVIS_CITY` | where you live, from memory | dashboard weather, e.g. `Cortez, Colorado` |
| `JARVIS_UNITS` | `fahrenheit` | or `celsius` |
| `JARVIS_HUD_PORT` | `8765` | |

## Layout

```
jarvis/
  main.py      loop: listen → think → speak
  voice.py     mic + silence detection, Whisper, `say`, wake word
  brain.py     Claude Agent SDK client, system prompt; tools served as an in-process MCP server
  tools/       mac, info, memory, calendar, mail, extras (each @tool registers itself)
  hud/         event bus, local server, panel refreshers, static/index.html (the dashboard)
```

To add a skill, write a function in `jarvis/tools/` with the `@tool(...)` decorator and import the module in `tools/__init__.py`.

## Notes

- Usage counts against your Claude plan's limits. Anthropic's docs point developers to API keys for apps they build; using a subscription for your own personal script isn't clearly addressed.
- Only web search/fetch and Jarvis's own tools are enabled. Claude Code's file and shell tools, your Claude Code settings, CLAUDE.md files and plugins are all switched off.
- Calendar listing via AppleScript may miss repeating events.
- The wake-word model downloads from the openWakeWord GitHub releases on first `--wake` run.
