# Jarvis: full guide

(The short version is in the [README](../README.md).) A voice assistant for your Mac. You talk, local Whisper transcribes, Claude (Opus 5.5) thinks and uses tools, and macOS reads the reply aloud. It runs on your Claude subscription through the Claude Agent SDK, which drives a bundled copy of Claude Code.

## Setup

Needs Python 3.10+ (this setup uses Python 3.12 from [uv](https://docs.astral.sh/uv/)).

```bash
~/.local/bin/uv venv --python 3.12 .venv
~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt   # includes discord.py (optional Discord bridge)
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

**When Claude can't answer.** Jarvis runs on your Claude subscription, so the voice chat, the background jobs and night
shift all draw on the same usage limit. When it's used up, Jarvis says so **once**, with the reset time ("I've hit the
Claude usage limit, so I can't think until 5:50 PM…"), then pauses until that time:
- It doesn't send anything to Claude, so room chatter gets silence. The dashboard shows `(stayed quiet: out of Claude usage until 5:50 PM)`.
- If a phrase has "Jarvis" in it, or you type, you get a short "I'm still out of Claude usage until 5:50 PM."
- Background jobs are skipped, and night shift waits. If the limit stops an overnight shift, it starts again after the reset, on the same branch.
- After the reset time it simply tries again.

Other errors are spoken the first time only. For the next 10 minutes they're repeated only if you say "Jarvis" or type.
Every error, with Claude's full message, goes to `data/errors.log`. (Before this, on Dec 6 Jarvis said "Something went wrong
reaching Claude" 41 times in two hours, mostly to room chatter, during a usage limit.)

On first run, macOS will ask your terminal for **Microphone** access, and later for **Automation** access (Calendar, Reminders, System Events) when Jarvis first uses those apps. Approve them in the dialogs or under System Settings › Privacy & Security.

## Dashboard (`--hud`)

`--hud` starts a small local web server and opens the dashboard in your browser. Press **F** (or the corner button) for full screen and **/** to jump to the command box.

- **Center:** a reactor animation that changes with what Jarvis is doing (blue listening and reacting to your voice, amber thinking, green speaking), with the latest reply under it and a box to type commands.
- **Left:** weather, today's calendar, reminders. **Right:** the conversation and a feed of the tools Jarvis uses.
- **Bottom:** CPU, memory, disk and load; Spotify's now playing; NPR headlines.

Weather uses `JARVIS_CITY` from `.env`, or else where you've told Jarvis you live. The first time the dashboard reads Calendar, Reminders or Spotify, macOS asks for permission. Commands typed into the dashboard run right away while Jarvis is listening; if you've switched to typing in the terminal, they wait until you send your next terminal message.

The server only listens on your Mac, and each run uses a fresh secret key built into the page, so other websites can't read the dashboard or send Jarvis commands.

### HUD visuals

While Jarvis explains something visual, it can put a holographic panel over the reactor: a diagram, a chart, a picture or 3D render, a bullet card, or a title card. The panel unfolds, diagram lines draw themselves in, bullets type in one by one and chart bars grow. One visual is up at a time. A new one replaces the old one, and **Esc** clears it. Just ask: "show me how the EMG control works", "chart the torque", "put the parts list up".

| Kind | Content |
|---|---|
| `title` | a big title card (content = subtitle) |
| `bullets` | up to 8 lines |
| `svg` | SVG markup, or a file in `jarvis/hud/static/visuals/` such as `visuals/exo/emg_flow.svg` |
| `mermaid` | Mermaid diagram source, drawn in the browser. Needs internet the first time (jsdelivr). If that fails, the source is shown instead |
| `chart` | `{"type": "bar" or "line", "labels": [...], "series": [{"name", "values"}], "unit", "y_label"}` |
| `image` | a picture or render: a file in `static/visuals/`, `data/visuals/`, `~/jarvis-nightshift/projects/exoskeleton/`, or a folder you list in `JARVIS_VISUAL_DIRS` |

**Scripted explainers (filming in one take).** A *sheet* in `jarvis/hud/sheets/<name>.json` is a list of beats. Each beat is `{"say": "...", "visual": {kind, title, content, caption}}`. Playing it shows each visual, waits about 0.6 s for the panel to unfold, then Jarvis speaks the line and moves on to the next beat. The voice drives the timing, so the visuals stay in step. There are two ways to play one:
- Ask Jarvis: "present the exoskeleton explainer". That's the `present_visuals` tool. It only plays when you ask.
- Play it on its own, without starting Jarvis:
  ```
  .venv/bin/python -m jarvis.hud.present --list
  .venv/bin/python -m jarvis.hud.present exo_explainer             # opens the HUD, waits for it, 5 s countdown, then plays with Jarvis's voice
  .venv/bin/python -m jarvis.hud.present exo_explainer --no-voice  # visuals only, timed by word count (for your own voiceover)
  .venv/bin/python -m jarvis.hud.present exo_explainer --audio ~/Movies/exo_vo.mp3  # play a recorded voiceover (e.g. ElevenLabs)
  ```
  To line a sheet up with a recording, give beats an `"at"` cue in seconds from the start (for example `"at": 12.4`), and each visual waits for its cue. Other optional beat fields: `"seconds"` (how long a line takes when Jarvis isn't speaking) and `"lead_in"` (the pause after a visual appears, 0.6 s by default).

**Present mode for filming.** Press **P** on the HUD, or open it with `?present` (the presenter does this for you). It hides the side and bottom panels so it's just the top bar, the reactor and a bigger stage. Press **F** for full screen.

**Sheets included:**
- **`exo_explainer`** (7 beats, about 60 s): the Mark I segment from the exoskeleton README §12. Title, then the EMG flow diagram, the elbow-assist diagram, a torque chart, the safety card, the gym-test diagram and a closing title.
- **`exo_build_overview`** (4 beats): the priority-1 order list, the wiring and kill-chain diagram, the proportional-control chart and the Holo-Viewer concept render.
- **Night Shift Labs Episode 2 (the nervous system)**, five short segments, one per spot where Jarvis talks in the episode (plan: `~/jarvis-nightshift/projects/exoskeleton/EPISODE_02_PLAN.md`): `exo_ep02_parts` (status report, ~19 s), `exo_ep02_how_emg` (EMG signal stages + battery-only wiring, ~40 s), `exo_ep02_calibration` (rest/max + what the motor will do, ~31 s), `exo_ep02_failsafe` (play it right after the pad-pull take, ~23 s), `exo_ep02_outro` (next: the muscle, ~15 s).

**To make your own:** copy a sheet, put SVGs or images in `static/visuals/`, and run `python -m unittest tests.test_visuals`. It checks every sheet and file.

**Safety:**
- **SVG is cleaned twice,** on the server and in the page. Scripts, event handlers, `foreignObject` and external links are removed.
- **Images outside `static/visuals/` come only from the allowed folders.** Each is served under a random id that needs the dashboard's secret key.
- **Night shift and routines don't get these tools.** They aren't in the safe tool set, so only you, talking to Jarvis, can put visuals up or play a sheet.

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
| Memory | remembers facts about you across sessions (`data/memory.json`) · remembers recent conversations across restarts (see below) · notes · macOS Reminders |
| Calendar | lists and adds events through the Calendar app (add your Google/iCloud account in System Settings › Internet Accounts). Adding an event asks first. |
| Email | lists and reads Gmail, saves **drafts** you review and send yourself. Jarvis can't send email. |
| Camera (off by default) | "What do you see?" takes one webcam snapshot and describes it. Only when you ask. |
| Screen control (off by default) | Looks at your screen when you ask; clicks, scrolls, types and presses keys in batches you approve (e.g. filling out a web form). Never types passwords or payment details; submit/send/buy clicks need their own yes. |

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

### Screen control (optional, experimental)

Jarvis can look at your screen and, with your approval, click, scroll, type and press keys: "what's this error
on my screen?", "fill out this job application with my details", "scroll down and click Next". It's **off**
until you turn it on, and every batch of actions waits for your yes.

**Setup (about 2 minutes):**

1. Run `.venv/bin/python -m jarvis --screen-test` in Terminal.
   - The first run compiles a small helper (`jarvis/native/jarvis_screen.swift`, about 20 s; needs the Xcode
     command line tools, which echo cancellation already uses).
   - macOS asks for two permissions for **Terminal** (or whichever app you run Jarvis in: iTerm, VS Code...):
     - **Accessibility** (System Settings › Privacy & Security › Accessibility): lets it click and type, and
       read what's under the mouse (button names, whether a field is a password field).
     - **Screen & System Audio Recording** (Privacy & Security › Screen & System Audio Recording, the
       *Screen & System Audio Recording* list, not "System Audio Recording Only"): lets it take screenshots.
   - Turn both on, **quit Terminal completely** (Cmd+Q; macOS only applies them to a fresh start), reopen it and
     run `--screen-test` again. It should say both are granted, save `data/screen-test.jpg`
     (`open data/screen-test.jpg`), name the thing under your mouse, flash the red border for 3 seconds, and
     offer to wiggle the mouse in a small square to prove control works.
2. Turn it on: add `JARVIS_SCREEN_CONTROL=on` to `.env`, or start with `--screen-control`, or say
   **"turn on screen control"** (that asks you to approve). "Turn off screen control" and "is screen control on?"
   work any time. A voice "on" lasts until Jarvis restarts.

**How it works:** Jarvis takes a screenshot of the main display (scaled to 1280 px wide, kept in memory only),
decides on a short batch of steps (click this field, type this, press Tab, ...), and shows you the batch on screen
and out loud. After you say yes it does them, takes a fresh screenshot to check the result, and plans the next
batch. While it's in control a **red border and banner** show on screen (and on the dashboard, with a **Stop**
button). **Move the mouse to stop it** at once; it won't pick up again until your next request.
Answering by voice is smoothest. If you answer in Terminal or on the dashboard instead, that window comes to the
front, so Jarvis brings the approved app and window back before carrying on (and only that app).

**Rules enforced in code** (`jarvis/tools/screen.py`), not just asked of the model:
- **You approve each batch.** The approval shows every step, including the exact text it will type.
- **The final step needs its own yes.** A click on anything that reads like Submit, Send, Buy, Pay, Place
  order, Apply, Post, Confirm, Delete, Agree or Share (it reads the button's real name through Accessibility,
  as well as Jarvis's own description), and any Return/Enter key press (except in a search box), asks you again
  for that exact step, even inside an approved batch. Say no and it stops and leaves it to you.
- **No passwords or payment info.** It refuses to type into password fields (macOS marks them as secure),
  into fields labelled like card number, CVV, expiry date, PIN, bank, routing or account number, social security
  number or one-time code, and refuses any text that looks like a card number (Luhn check) or one of the keys in
  your `.env`.
- **Off-limits apps:** terminals (typing there would reach the shell and skip `run_shell`'s approval), password
  managers and Keychain, System Settings (where these permissions live), Script Editor/Automator/Shortcuts,
  PayPal/Venmo/Cash App/Coinbase/Robinhood/Quicken. Set `JARVIS_SCREEN_APPS=Safari,Google Chrome` to allow
  *only* those apps; the off-limits list still wins.
- **Right window, right spot:** every step checks the approved app is still in front, and a click is refused if
  the spot belongs to another app (the Dock, a notification, the menu bar icons). It can't press Cmd+Tab,
  Cmd+Space or other app-switching, logout or force-quit shortcuts; it switches apps with `open_app`. It never
  touches the Jarvis dashboard, and can't act while another approval is waiting.
- **Look before acting:** coordinates must come from a screenshot taken during this request.
- **Hard limits per request:** 12 approved batches, 60 actions, 15 per batch, 20 screenshots a minute.
- **Live conversation only:** the night shift and routines can't use it.
- **Audit log:** every step, approval, refusal and stop goes to `data/screen_actions.log` (typed text is logged
  by length only).

Limits worth knowing: only the main display; apps that don't expose accessibility info (some games, some
Electron apps) can't be typed into, since Jarvis can't confirm a text field has focus; and it's slower than you,
roughly 5 to 15 seconds per batch plus your approval.

### Conversation memory

Jarvis remembers what you talked about last time, even after a quit, crash or restart.

- **Notes on each conversation.** Every conversation gets a short note: topics, decisions, and pending items (what Jarvis promised, what you said you'd do). A conversation ends after 45 minutes with nobody talking. Notes are kept in `data/conversation_summaries.json`, at most 40 of 900 characters each.
- **When notes are written:**
  - while Jarvis says goodbye when you quit (up to 45 seconds; Ctrl-C skips it)
  - in the background on startup, for anything a crash or logout cut off
  - after "reset"
  - when you come back after a long break
- **What Jarvis reads on startup.** It loads the newest 3 notes. It also loads the end of the latest conversation word for word if that has no note yet (up to 30 messages), so nothing from a minute ago is lost.
- **Older conversations.** Ask "what did we decide about the exoskeleton last week?" and Jarvis looks it up with `recall_conversations`.
- **When Claude can't be reached,** Jarvis keeps a rough note of your own words instead.
- **Facts and notes are separate.** Saved facts (`remember`) and your notebook are untouched by this.
- **To start fresh,** delete `data/conversation_summaries.json`. Jarvis only summarizes the last 48 hours of the log after that, so nothing older comes back.
### Discord (talk to Jarvis from your phone)

A small Discord bot runs inside Jarvis. Message it from your phone and it goes to the same brain and tools
as voice, with a text reply. It answers **only your user ID**, in a DM or in one private channel you
choose, and ignores everyone else (strangers don't even get a reply).

**Set it up (about 5 minutes):**

1. **Install the library** (once). This adds `discord.py`. Your `.venv` was made with uv and has no pip, so:
   `~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt`
   (with a pip-based venv: `.venv/bin/pip install -r requirements.txt`).
2. **Create the bot.**
   1. Go to <https://discord.com/developers/applications> › **New Application**, and name it "Jarvis".
   2. Open the **Bot** tab and press **Reset Token**. Copy the token: it's shown only once, and it is a password.
   3. Still on **Bot**, under **Privileged Gateway Intents**, turn on **Message Content Intent** and save.
      (Without it Jarvis logs "Discord needs the Message Content intent".)
   4. Optional but recommended: turn **Public Bot** off so nobody else can add it to a server. If Discord
      refuses, first set **Installation › Install Link** to **None**.
3. **Make a private server** for it: in the Discord app, **+** › **Create My Own** › **For me and my friends**.
   Discord only lets you DM a bot you share a server with.
4. **Invite the bot with minimal permissions.** Copy the **Application ID** from **General Information**,
   then open this URL with it filled in and pick your private server:

   `https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot&permissions=68672`

   68672 = View Channels + Send Messages + Read Message History + Add Reactions. Nothing else: no admin,
   no managing anything.
5. **Find your user ID.** Discord › **Settings › Advanced › Developer Mode** on. Then long-press (phone)
   or right-click (desktop) your own name › **Copy User ID**. For a channel instead of DMs, right-click
   the channel › **Copy Channel ID**.
6. **Put them in `.env`** (never commit it):
   ```
   DISCORD_BOT_TOKEN=the-token
   DISCORD_OWNER_ID=your-user-id
   # DISCORD_CHANNEL_ID=a-private-channel-id   (optional; DMs work without it)
   ```
7. **Restart Jarvis.** The terminal says `Discord connected as Jarvis#1234; answering only user …`.
   DM the bot "hi".

**How it behaves:**

- **Replies:** 👀 on your message means it's queued. One request runs at a time; if you're also talking to
  Jarvis at the Mac, the two take turns. Replies are text, not spoken, and long ones are split.
- **Approvals:** Shell commands, AppleScript, screen actions and new calendar events from a Discord request
  are asked **in Discord**. Tap **Approve** / **Decline** or reply yes / no.
  - **Only you can answer it.** Not by voice, the terminal or the HUD at home, and not by anyone else in
    the channel.
  - **Never automatic.** Screen control's auto-approve is off for Discord requests, so every batch is asked.
  - **No answer in 5 minutes** (`JARVIS_DISCORD_APPROVAL_SECONDS`) counts as no.
- **The webcam is off for Discord requests** by default, so nobody at home is watched remotely.
  `JARVIS_DISCORD_CAMERA=on` allows it.
- **Messages from Jarvis:** what Jarvis announces on its own (night shift finished, routines, heads-ups,
  alerts) is also sent to your DMs while you're away. "Away" means the Mac has been idle for 5 minutes, or
  you've messaged from Discord in the last 30. `JARVIS_DISCORD_NOTIFY=always` / `off` changes that. You can
  also ask "DM me that list" (the `send_discord_message` tool).
- **Night shift messages:** night shift can't send anything itself, but if a task says "send me a Discord
  message with…", it writes the message to `~/jarvis-nightshift/reports/<date>.discord.md`. When the shift
  ends, Jarvis DMs that file to you (away or not; only to you). Without Discord, it becomes a quiet
  announcement for the morning briefing. A file from an earlier run isn't sent again.
- **"reset"** clears the conversation, like at the Mac. **"quit"** doesn't work from Discord: Jarvis can
  only be shut down at the Mac.
- **Logging:** Discord conversations go in the same log as voice (marked as Discord), so conversation
  memory notes include them. Messages from Discord don't count as you being at the Mac, so night shift
  isn't stopped by them.
- **If something's off:**
  - **No token**, or **discord.py not installed:** Jarvis starts normally and prints one line saying why
    Discord is off.
  - **A rejected token** (or the missing intent) stops the bridge with a message instead of retrying.
  - **Network drops** reconnect by themselves, with backoff.

## Jarvis's voice (and when it cuts out)

### The ElevenLabs voice (Dec 9, 2026)

With `ELEVENLABS_API_KEY` in `.env`, Jarvis speaks with ElevenLabs voice **`MwOamgNkhLHYg982V5m3`** (the one you
picked on Dec 9) using the **`eleven_flash_v2_5`** model and the **streaming** endpoint (~0.5 s to first audio).
It slots into the pipeline below: each sentence is fetched one ahead while the previous one plays, written to a WAV,
and played with `afplay`, so the cut-out checks and the speech log work exactly as before.

**It falls back to macOS `say` by itself, sentence by sentence, so Jarvis never goes silent:**

| What happened | What Jarvis does |
|---|---|
| No network, DNS failure, no answer within 4 s, 5xx | `say` for that sentence, then ElevenLabs rests 60 s (30 s for 5xx) before trying again |
| 429 (too many requests at once) | `say`, retry after 20 s |
| Out of credits (`quota_exceeded`) or past `JARVIS_ELEVEN_DAILY_CHARS` | `say` for the rest of the day |
| Bad key or missing permission (401/403) | `say` until Jarvis restarts (fix the key, then restart) |

Each sentence in `data/speech.jsonl` now has `"engine": "eleven"` or `"say"` (with `"fallback": "<reason>"`), plus
`first_audio_s` for ElevenLabs. **Credits:** characters sent, requests, fallbacks and the character cost ElevenLabs
reports are added up per day in `data/elevenlabs_usage.json`. Ask *"how many ElevenLabs credits have you used?"*
(the `speech_report` tool) or run `--speech-test`, which ends with today's usage. Flash v2.5 is billed per character
(0.5 to 1 credit per character depending on your plan), so a typical 2-sentence reply is about 100 credits.

The key only needs **Text to Speech** access. Jarvis never lists voices (your key has no `voices_read`, and it doesn't
need it). HUD presentations (`python -m jarvis.hud.present <sheet>`) speak through the same voice.

| Setting | Default | |
|---|---|---|
| `ELEVENLABS_API_KEY` | none | set → ElevenLabs is on |
| `JARVIS_TTS_ENGINE` | `eleven` when a key is set | `say`: keep the macOS voice even with a key |
| `JARVIS_VOICE_ID` | `MwOamgNkhLHYg982V5m3` | any voice ID from your ElevenLabs library |
| `JARVIS_ELEVEN_MODEL` | `eleven_flash_v2_5` | e.g. `eleven_turbo_v2_5`, or `eleven_multilingual_v2` (nicer, slower, twice the credits) |
| `JARVIS_ELEVEN_FORMAT` | `pcm_22050` | `pcm_16000` / `pcm_24000` |
| `JARVIS_ELEVEN_DAILY_CHARS` | `0` (no cap) | e.g. `20000`: past that, `say` for the rest of the day |
| `JARVIS_VOICE_SPEED` | normal | `0.7` to `1.2` |

`JARVIS_VOICE` (default `Daniel`) is now only the **fallback** voice.

### The pipeline

Jarvis used to speak with macOS `say`. Until Dec 2026 each reply was one `say` call that synthesized the speech **while**
playing it. When the Mac was busy (the Holo-Viewer's camera and body tracking, a screen recording, Whisper), the
synthesizer could fall behind and the voice stuttered or dropped out mid-sentence, and nothing recorded it.

Now each reply is split into sentences. Each sentence is rendered to a WAV with `say -o`, one sentence ahead, and played
with `afplay`. Playback can't run out of audio, because the next sentence is already finished before it starts.
Every sentence is checked and logged to `data/speech.jsonl`:

- **Stopped early:** `afplay` ended well before the sentence's length (killed, or a device error). It's logged as
  `"cut": "early_exit"` and the sentence is played once more.
- **Went silent:** with echo cancellation on, the audio helper hears everything the Mac plays. If it hears nothing
  for 0.4 s or more while the sentence should be audible, that's logged as `"cut": "dropout"`. That means the sound
  dropped below Jarvis, at the device level.
- **Context:** Mac load, the output device, and whether the echo helper restarted (default mic or speakers
  changed). Helper restarts and warnings are logged as events too.

If rendering fails (an unusual voice, say), that sentence falls back to plain `say` and is logged as `"mode": "direct"`.

**Check it:** run `.venv/bin/python -m jarvis --speech-test` (add `--echo-cancel` to watch the tap too). It speaks
a test paragraph 3 times and prints what was cut. Open the Holo-Viewer or start a screen recording while it runs to
reproduce the old conditions. You can also ask Jarvis "has your voice been cutting out?" (the `speech_report` tool).

| Setting | Default | |
|---|---|---|
| `JARVIS_TTS_PLAYBACK` | `render` | `direct`: the old one-shot `say` (no cut-out checks) |
| `JARVIS_SPEECH_RETRY` | `on` | `off`: don't replay a sentence that stopped early |

## Speech recognition

Jarvis transcribes locally with Whisper (`faster-whisper`, model `base.en` unless `JARVIS_WHISPER` says otherwise).
Whisper guesses unusual words from sound alone, so names come out wrong ("Hey Jonas", "bamboo lab", "Chad GBT").
Three things help, and the first two are on by default:

- **Vocabulary prompt.** Before each transcription Whisper is primed with a short line such as
  "Hey Jarvis. Jarvis, Prompt to Play, Godot, Bambu Lab, ESP32, ChatGPT, … Knight to c3, bishop takes e5." Add your
  own words with `JARVIS_STT_VOCAB` or `data/stt_vocab.txt`. In testing this took "Jarvis" from 12/15 to 15/15
  right, with no made-up words on music or silence.
- **Small fixes** (`jarvis/stt.py`) for misses that still slip through. They only fire in narrow contexts: "Hey
  drivers," / "Drivers, …" at the start → Jarvis, "bamboo lab" → Bambu Lab, "Chad GBT" → ChatGPT, "night to f3" →
  knight, "sea three" → c3. "My printer drivers stopped working" is left alone.
- **A bigger model.** `JARVIS_WHISPER=small.en` (about 250 MB download, roughly 2 to 3 times slower than base on
  the CPU) or, on the Apple GPU, `JARVIS_STT_BACKEND=mlx` with `large-v3-turbo` (after `.venv/bin/pip install
  mlx-whisper`; 1.6 GB download, about 2 GB of RAM while running). Try them on your own voice first:
  `~/jarvis-nightshift/projects/stt-upgrade/my_voice_test.py`.

The startup log shows what's in use, e.g. `Speech: base.en (faster-whisper) on cpu, beam 5, vocabulary prompt on, fixes on`.

## Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `JARVIS_MODEL` | `claude-opus-5-5` | |
| `JARVIS_EFFORT` | `low` | `medium`/`high` think harder but answer slower |
| `JARVIS_VOICE` | `Daniel` | the macOS fallback voice (any from `say -v '?'`); with `ELEVENLABS_API_KEY` set Jarvis speaks with ElevenLabs `JARVIS_VOICE_ID` (see Jarvis's voice) |
| `JARVIS_WHISPER` | `base.en` | speech model: `small.en` is more accurate, `large-v3-turbo` most accurate but slower on CPU (see Speech recognition) |
| `JARVIS_STT_BACKEND` | `faster-whisper` | `mlx`: MLX Whisper on the Apple GPU (needs `pip install mlx-whisper`; model `turbo` by default) |
| `JARVIS_STT_DEVICE` | `cpu` | `mps`: try faster-whisper's experimental Apple GPU backend (falls back to CPU) |
| `JARVIS_STT_BEAM` | `5` | `1` is a little faster, `5` a little more accurate |
| `JARVIS_STT_PROMPT` | `on` | `off` stops priming Whisper with your vocabulary |
| `JARVIS_STT_VOCAB` | | extra words to prime with, comma separated, e.g. `Common Plate,MyoWare` (also `data/stt_vocab.txt`, one per line) |
| `JARVIS_STT_FIXES` | `on` | `off` stops the small transcript fixes ("Hey drivers," → "Hey Jarvis,") |
| `JARVIS_CITY` | where you live, from memory | dashboard weather, e.g. `Denver, Colorado` |
| `JARVIS_UNITS` | `fahrenheit` | or `celsius` |
| `JARVIS_HUD_PORT` | `8765` | |
| `JARVIS_CAMERA` | `off` | `on` lets Jarvis take a webcam snapshot when you ask (see Camera setup) |
| `JARVIS_CAMERA_DEVICE` | built-in camera | part of a camera's name, or its number from `--camera-test` |
| `JARVIS_CAMERA_SAVE` | `off` | `on` keeps the latest snapshot in `data/camera/last.jpg` |
| `JARVIS_ECHO_CANCEL` | `off` | `on` subtracts what the Mac is playing from the mic (see Echo cancellation) |
| `JARVIS_SCREEN_CONTROL` | `off` | `on` lets Jarvis see the screen and, with your approval, click and type (see Screen control) |
| `JARVIS_VISUAL_DIRS` | none | extra folders (colon-separated) the HUD may show images from |
| `JARVIS_SCREEN_APPS` | any app not off limits | comma-separated app names screen control may drive, e.g. `Safari,Google Chrome` |
| `JARVIS_TTS_PLAYBACK` | `render` | `direct`: one plain `say` per reply, like before Dec 2026 (see Jarvis's voice) |
| `JARVIS_SPEECH_RETRY` | `on` | `off`: don't replay a sentence whose playback stopped early |
| `JARVIS_VOICE_APPROVAL` | `on` | `off`: approvals only from the terminal or dashboard, not by voice |
| `JARVIS_STAY_QUIET` | `on` | `off`: answer everything the mic hears, even if it doesn't sound like it's for Jarvis |
| `JARVIS_ADDRESS` | `off` | `name`: drop spoken phrases that don't say "Jarvis" before Claude sees them, except follow-ups (see Strict name mode) |
| `JARVIS_FOLLOWUP_SECONDS` | `20` | with `JARVIS_ADDRESS=name`: how long after Jarvis speaks you can answer without the name (`0` = always say it) |
| `JARVIS_CONVO_MEMORY` | `on` | `off`: don't summarize conversations or load them on startup (see Conversation memory) |
| `JARVIS_CONVO_MEMORY_LOAD` | `3` | how many recent conversation notes Jarvis reads on startup (0 to 10) |
| `DISCORD_BOT_TOKEN` | none | turns on the Discord bridge (see Discord) |
| `DISCORD_OWNER_ID` | none | your Discord user ID: the only person it answers |
| `DISCORD_CHANNEL_ID` | none | one private server channel it also answers in (DMs always work) |
| `JARVIS_DISCORD` | `on` if a token is set | `off` disables the bridge without removing the token |
| `JARVIS_DISCORD_NOTIFY` | `away` | when announcements are DMed to you: `away`, `always`, `off` |
| `JARVIS_DISCORD_AWAY_SECONDS` | `300` | Mac idle this long counts as away |
| `JARVIS_DISCORD_APPROVAL_SECONDS` | `300` | an approval in Discord with no answer by then is declined |
| `JARVIS_DISCORD_CAMERA` | `off` | `on` lets requests sent from Discord use the webcam |
| `JARVIS_ERROR_LOG` | `on` | `off`: don't write Claude errors and usage-limit pauses to `data/errors.log` |

## Layout

```
jarvis/
  main.py      loop: listen → think → speak; approval prompts
  approval.py  approving by voice ("yes" / "no")
  voice.py     mic + silence detection, Whisper, `say`, wake word
  aec.py       echo canceller (numpy); echo.py runs it on the mic + system audio from native/jarvis_audio.swift
  brain.py     Claude Agent SDK client, system prompt; tools served as an in-process MCP server
  tools/       mac, info, memory, calendar, mail, extras, automation, vision, hearing, screen, visuals, remote (each @tool registers itself)
  native/      Swift helpers, compiled on first use: jarvis_audio (mic + system audio), jarvis_screen (clicks, keys, overlay)
  hud/         event bus, local server, panel refreshers, static/index.html (the dashboard);
               visuals.py + static/visuals.js (HUD visuals), sheets/ (scripted explainers), present.py
  auto/        scheduler, briefing/alerts/email/routines, night shift, presence detection
  login.py     start-at-login LaunchAgent
  limits.py    usage limits and errors: pause until the reset, say it once, log to data/errors.log
  convo_memory.py  notes on past conversations (written on quit/startup), loaded into the system prompt
  discord_bridge.py  the Discord bot: owner-only messages in, text replies and DMs out, approvals in Discord
```

To add a skill, write a function in `jarvis/tools/` with the `@tool(...)` decorator and import the module in `tools/__init__.py`.

## Notes

- Usage counts against your Claude plan's limits. Anthropic's docs point developers to API keys for apps they build; using a subscription for your own personal script isn't clearly addressed.
- Only web search/fetch and Jarvis's own tools are enabled. Claude Code's file and shell tools, your Claude Code settings, CLAUDE.md files and plugins are all switched off.
- Calendar listing via AppleScript may miss repeating events.
- The wake-word model downloads from the openWakeWord GitHub releases on first `--wake` run.

## Identity gates: only answer you (voiceprint / face) — optional, OFF by default

Set `JARVIS_GATE` in `.env` to `off` (default), `voice`, `face`, `either` or `both`. Only spoken requests are gated
(typing, the HUD and Discord aren't). Checks run alongside speech-to-text. Every decision goes to `data/gate.jsonl`
(scores only). Rejected speech is shown as "(stayed quiet: not a voice or face I know)" and never reaches Claude.

**Voice:** `.venv/bin/python -m jarvis.identity enroll-voice McKade` (read the prompts for 60 s at your usual spot),
then `... test-voice` (live ACCEPT/reject with scores). Enroll others the same way (`enroll-voice Veronica`), or from a
recording with `--file`. Built-in backend (numpy) works out of the box. For real accuracy, drop a speaker model in
`data/models/` and re-enroll:
`mkdir -p data/models && curl -L -o data/models/wespeaker_en_voxceleb_resnet34.onnx https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34.onnx`
Tuning: `JARVIS_VOICE_THRESHOLD` (overrides the personal one), `JARVIS_GATE_STICKY` (s a short "yes" rides on the last
accepted request, default 60), `JARVIS_VOICEPRINT_BACKEND=auto|builtin|onnx`.

**Face:** `... enroll-face McKade a.jpg b.jpg c.jpg` (or `--webcam 5`), then `... test-face`. Uses Apple Vision through
`data/bin/jarvis-face` (built on first use). Only feature vectors are saved (`data/faceprints.json`); check frames stay in
memory. Camera light comes on ~1 s per check; a match is reused for `JARVIS_FACE_FRESH` s (default 20).
`JARVIS_FACE_THRESHOLD` overrides. `JARVIS_FACE_CPU=1` if Vision errors out.

**Forget:** `... list`, `... forget NAME [--face]`, or delete `data/voiceprints.json` / `data/faceprints.json`.

## Strict name mode: only phrases that say "Jarvis" (optional, OFF by default)

Set `JARVIS_ADDRESS=name` in `.env` and restart. Every spoken phrase is still transcribed on the Mac, but one that
doesn't contain "Jarvis" is dropped right there. TV, music, the cat and side conversations never reach Claude, so
nothing gets answered by mistake and no Claude call is spent on them. You'll see
`(ignored "...": didn't say "Jarvis")` in the terminal and "(stayed quiet: no "Jarvis", so not for me)" on the HUD.

- **The name can be anywhere:** "Jarvis, what's the weather?" and "What's the weather, Jarvis?" both count.
  So do the usual mishearings: Jervis and Javis anywhere, and Travis, drivers, Jonas or service as the first word.
- **Follow-ups don't need it.** For `JARVIS_FOLLOWUP_SECONDS` (default 20) after Jarvis finishes speaking a reply or an
  announcement, and after any phrase that said the name, you can just say "yeah" or "go ahead". Claude still decides
  whether those were for it, as today.
- **What it doesn't touch:** spoken yes/no approvals, typing, the HUD and Discord.
- **Stacks with the identity gate:** with `JARVIS_GATE=voice` as well, a phrase has to say "Jarvis" and be in your
  voice.
- **`--wake` is different:** it waits for the sound "Hey Jarvis" (openWakeWord) before it records, so the filter is skipped
  there.
- **Trade-off:** a first request without the name ("Help me.") is dropped. Say it again with "Jarvis".

