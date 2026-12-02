# Jarvis: full guide

(The short version is in the [README](../README.md).) A voice assistant for your Mac. You talk, local Whisper transcribes, Claude (Opus 5.5) thinks and uses tools, and macOS reads the reply aloud. It runs on your Claude subscription through the Claude Agent SDK, which drives a bundled copy of Claude Code.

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

**Approving by voice.** When Jarvis needs your OK (a shell command, an AppleScript, a new calendar event), he says
what he wants to do, e.g. "May I run a command? Merge the webcam branch. Say yes or no", and listens. Only a short
answer that *starts* with a clear yes or no counts ("Yes", "Yeah, do it", "Go ahead", "No thanks", "Not now"); anything
else, like the TV or someone else talking, is ignored, and he asks "was that a yes or a no?" once. Typing `y`/`n` in the
terminal or clicking the dashboard buttons still works at the same time. With no answer for 3 minutes, it counts as no.
The full command is always shown in the terminal. In typing mode it's terminal/dashboard only. `JARVIS_VOICE_APPROVAL=off` turns voice answers off.

**Staying quiet.** The microphone hears everything in the room, so Jarvis can decide a phrase wasn't meant for him
(you talking to someone or the dog, another person, the TV) and say nothing. The terminal shows
`(not for me, staying quiet)`. Typed messages always get an answer. `JARVIS_STAY_QUIET=off` makes him answer everything again.

On first run, macOS will ask your terminal for **Microphone** access, and later for **Automation** access (Calendar, Reminders, System Events) when Jarvis first uses those apps. Approve them in the dialogs or under System Settings › Privacy & Security.

## Dashboard (`--hud`)

`--hud` starts a small local web server and opens the dashboard in your browser. Press **F** (or the corner button) for full screen and **/** to jump to the command box.

- **Center:** a reactor animation that changes with what Jarvis is doing (blue listening and reacting to your voice, amber thinking, green speaking), with the latest reply under it and a box to type commands.
- **Left:** weather, today's calendar, reminders. **Right:** the conversation and a feed of the tools Jarvis uses.
- **Bottom:** CPU, memory, disk and load; Spotify's now playing; NPR headlines.

Weather uses `JARVIS_CITY` from `.env`, or else where you've told Jarvis you live. The first time the dashboard reads Calendar, Reminders or Spotify, macOS asks for permission. Commands typed into the dashboard run right away while Jarvis is listening; if you've switched to typing in the terminal, they wait until you send your next terminal message.

The server only listens on your Mac, and each run uses a fresh secret key built into the page, so other websites can't read the dashboard or send Jarvis commands.

## Automations

While Jarvis is running it also works on its own. Announcements are spoken at a safe moment (never while it's listening to you) and show on the dashboard marked "auto". During the night window they stay quiet and are saved for the morning briefing. Change any setting by asking Jarvis ("move my briefing to 8", "turn off email alerts"), or with the `automation_settings` tool.

| Automation | What it does |
|---|---|
| Morning briefing | The first time you're at the Mac after 7:30 (until noon): weather, today's calendar, due reminders, important email, last night's night shift report, a couple of headlines. "Give me my briefing" works any time. |
| Heads-up alerts | 10 minutes before calendar events, and when a reminder comes due. |
| Email watch | Every 5 minutes, checks for new Gmail and mentions only the ones that look important. Needs the Gmail app password in `.env`. |
| Routines | Plain-English schedules: "every weekday at 5pm remind me to stretch", "Sundays at 7pm look at my calendar and plan my week". |
| Night shift | Works on its own while you're away: queued tasks first ("queue the phone gateway for night shift"), otherwise whatever you were working on recently. Starts during the night window (11pm to 6:30am) once you've been away 10 minutes, or any time you've been away 45 minutes with tasks queued, or when you say "start night shift". Stops when you come back. |

**Night shift doesn't ask for approval, so it's fenced in:**
- Shell commands run in Claude Code's sandbox, and it can only create or edit files in `~/jarvis-nightshift`.
- It changes Jarvis's own code only in a clone at `~/jarvis-nightshift/jarvis`, on a `nightshift/<date>` branch. Nothing reaches `~/jarvis` until you merge it:
  ```bash
  git pull ~/jarvis-nightshift/jarvis nightshift/<date>
  ```
- It can read things, add notes and reminders, and save email drafts. It can't send anything, run unsandboxed commands, or use tools that normally need your approval.
- It writes a report to `~/jarvis-nightshift/reports/<date>.md`, which goes into your morning briefing. A step-by-step log is in `~/jarvis-nightshift/logs/`.

If an approval request sits unanswered for 2 minutes while you've been away 10 minutes, Jarvis declines it instead of waiting forever.

## Start at login

```bash
.venv/bin/python -m jarvis --install-login     # opens Jarvis with the dashboard in Terminal when you log in
.venv/bin/python -m jarvis --uninstall-login
```

It runs inside a Terminal window so it keeps Terminal's microphone and automation permissions. If Jarvis is already running, a second copy notices the busy dashboard port and exits.

## What it can do

| Area | Tools |
|---|---|
| Mac control | open, quit apps · open URLs · volume/mute · battery and running apps · shell commands and AppleScript (**you approve each one**: say yes/no, or answer in the terminal or dashboard) |
| Info | weather (Open-Meteo, no key) · web search (Claude's built-in search) |
| Memory | remembers facts about you across sessions (`data/memory.json`) · notes · macOS Reminders |
| Calendar | lists and adds events through the Calendar app (add your Google/iCloud account in System Settings › Internet Accounts). Adding an event asks first. |
| Email | lists and reads Gmail, saves **drafts** you review and send yourself. Jarvis can't send email. |
| Camera (off by default) | "What do you see?" takes one webcam snapshot and describes it. Only when you ask. |

### Email setup (optional)

1. Turn on 2-Step Verification for your Google account.
2. Create an app password at myaccount.google.com/apppasswords.
3. Put `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` in `.env`.

### Camera setup (optional)

Jarvis can take a webcam snapshot and describe it ("Hey Jarvis, take a look, what do you see?"). It's **off** until you turn it on.

1. Run `.venv/bin/python -m jarvis --camera-test` in Terminal. macOS asks whether **Terminal** may use the camera; click Allow. It saves a test picture to `data/camera-test.jpg` (`open data/camera-test.jpg` to check it).
   If you clicked Don't Allow earlier, turn Terminal on under System Settings › Privacy & Security › Camera and run the test again.
2. Add `JARVIS_CAMERA=on` to `.env` and restart Jarvis.

How it behaves:
- It only looks when you ask in that request; it's told never to look on its own, and the night shift and routines can't use the camera at all.
- The camera is open for about a second per snapshot (the green light comes on) and you hear a shutter sound.
- Pictures stay in memory and go to Claude with that one request. Nothing is saved unless you set `JARVIS_CAMERA_SAVE=on`, which keeps only the latest in `data/camera/last.jpg`.
- At most 4 snapshots a minute.
- It prefers the built-in FaceTime camera over an iPhone (Continuity Camera) and never uses screen capture. To choose another camera, set `JARVIS_CAMERA_DEVICE` to part of its name or its number; `--camera-test` lists them.
- Capture uses PyAV (installed with faster-whisper), so no extra installs.

### Echo cancellation (optional, experimental)

With this on, Jarvis subtracts whatever the Mac itself is playing (Spotify, YouTube, his own voice) from the
microphone, so he stops answering videos and song lyrics, and can hear you over music. It's **off** until you turn it on.

1. Start some music playing out loud from the Mac (not over Spotify Connect to a phone), then run
   `.venv/bin/python -m jarvis --echo-test` in Terminal; after a few seconds, talk over the music.
   - The first run compiles a small helper (`jarvis/native/jarvis_audio.swift`, about 20 s; needs the Xcode
     command line tools: `xcode-select --install`).
   - macOS asks to let Terminal use the microphone, and to record **system audio** (Screen & System Audio
     Recording › System Audio Recording Only). Allow both. Needs macOS 14.2 or later.
   - It prints levels every 2 s, saves `data/echo-test/mic.wav`, `playing.wav` and `cleaned.wav`
     (`afplay data/echo-test/cleaned.wav`), and shows what Whisper hears in the raw vs. cleaned audio.
2. If the cleaned audio sounds right, add `JARVIS_ECHO_CANCEL=on` to `.env` (or run with `--echo-cancel`) and restart.
3. Say "turn echo cancellation off" (or on, or "is echo cancellation on?") any time.

How it works: the helper builds a private aggregate device from your default mic plus a Core Audio tap on all
system output, so both come in on the same clock. `jarvis/aec.py` (numpy, ~1% of a core, 32 ms delay) learns how
the speakers sound at the mic and subtracts that. If anything goes wrong (helper won't build, permission denied, the
helper stops), Jarvis says so in the terminal and goes back to the plain microphone.
Wired headphones or AirPods need none of this; it's for the Mac's speakers or a speaker connected to the Mac.

## Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `JARVIS_MODEL` | `claude-opus-5-5` | |
| `JARVIS_EFFORT` | `low` | `medium`/`high` think harder but answer slower |
| `JARVIS_VOICE` | `Daniel` | any voice from `say -v '?'`; download nicer ones in System Settings › Accessibility › Spoken Content |
| `JARVIS_WHISPER` | `base.en` | `tiny.en` is faster, `small.en` more accurate |
| `JARVIS_CITY` | where you live, from memory | dashboard weather, e.g. `Denver, Colorado` |
| `JARVIS_UNITS` | `fahrenheit` | or `celsius` |
| `JARVIS_HUD_PORT` | `8765` | |
| `JARVIS_CAMERA` | `off` | `on` lets Jarvis take a webcam snapshot when you ask (see Camera setup) |
| `JARVIS_CAMERA_DEVICE` | built-in camera | part of a camera's name, or its number from `--camera-test` |
| `JARVIS_CAMERA_SAVE` | `off` | `on` keeps the latest snapshot in `data/camera/last.jpg` |
| `JARVIS_ECHO_CANCEL` | `off` | `on` subtracts what the Mac is playing from the mic (see Echo cancellation) |
| `JARVIS_VOICE_APPROVAL` | `on` | `off`: approvals only from the terminal or dashboard, not by voice |
| `JARVIS_STAY_QUIET` | `on` | `off`: answer everything the mic hears, even if it doesn't sound like it's for Jarvis |

## Layout

```
jarvis/
  main.py      loop: listen → think → speak; approval prompts
  approval.py  approving by voice ("yes" / "no")
  voice.py     mic + silence detection, Whisper, `say`, wake word
  aec.py       echo canceller (numpy); echo.py runs it on the mic + system audio from native/jarvis_audio.swift
  brain.py     Claude Agent SDK client, system prompt; tools served as an in-process MCP server
  tools/       mac, info, memory, calendar, mail, extras, automation, vision, hearing (each @tool registers itself)
  hud/         event bus, local server, panel refreshers, static/index.html (the dashboard)
  auto/        scheduler, briefing/alerts/email/routines, night shift, presence detection
  login.py     start-at-login LaunchAgent
```

To add a skill, write a function in `jarvis/tools/` with the `@tool(...)` decorator and import the module in `tools/__init__.py`.

## Notes

- Usage counts against your Claude plan's limits. Anthropic's docs point developers to API keys for apps they build; using a subscription for your own personal script isn't clearly addressed.
- Only web search/fetch and Jarvis's own tools are enabled. Claude Code's file and shell tools, your Claude Code settings, CLAUDE.md files and plugins are all switched off.
- Calendar listing via AppleScript may miss repeating events.
- The wake-word model downloads from the openWakeWord GitHub releases on first `--wake` run.
