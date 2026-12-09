"""Jarvis entry point.

    python -m jarvis            # voice: keeps listening after each reply; any key switches to typing
    python -m jarvis --wake     # same, but each request starts with "Hey Jarvis"
                                # (or JARVIS_ADDRESS=name: only phrases that say "Jarvis" anywhere, plus follow-ups)
    python -m jarvis --text     # type instead of talk (replies still spoken; add --mute to silence)
    python -m jarvis --hud      # also open the full-screen dashboard in your browser
    python -m jarvis --echo-cancel   # ignore what the Mac itself is playing (or JARVIS_ECHO_CANCEL=on)
    python -m jarvis --screen-control   # let Jarvis see and (with approval) click and type (or JARVIS_SCREEN_CONTROL=on)
    python -m jarvis --screen-test      # set up and check screen control's macOS permissions
    python -m jarvis --speech-test      # speak a test paragraph and report any cut-outs (log: data/speech.jsonl)
"""
from __future__ import annotations

import argparse
import fcntl
import os
import select
import subprocess
import sys
import termios
import threading
import time
import tty
import warnings
from pathlib import Path

try:
    import readline  # noqa: F401  (arrow keys and history while typing)
except ImportError:
    pass

warnings.filterwarnings("ignore", message=".*OpenSSL.*")

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from claude_agent_sdk import CLINotFoundError  # noqa: E402

from . import address, convo_memory, limits, tools  # noqa: E402
from .brain import Brain, NotSignedIn, is_quiet  # noqa: E402
from .auto import presence  # noqa: E402
from .hud import bus  # noqa: E402
from .voice import Mouth, chime  # noqa: E402

DIM, CYAN, YELLOW, RESET = "\033[2m", "\033[36m", "\033[33m", "\033[0m"
REFRESH = {"add_reminder": "reminders", "create_event": "calendar", "spotify": "music"}
QUIT = {"quit", "exit", "goodbye", "goodbye jarvis", "shut down", "that's all"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Jarvis voice assistant")
    ap.add_argument("--text", action="store_true", help="type instead of speaking")
    ap.add_argument("--wake", action="store_true", help='hands-free: wait for "Hey Jarvis"')
    ap.add_argument("--mute", action="store_true", help="don't speak replies")
    ap.add_argument("--voice", default=os.getenv("JARVIS_VOICE", "Daniel"), help="macOS voice (see `say -v '?'`)")
    ap.add_argument("--whisper", default=os.getenv("JARVIS_WHISPER", "base.en"), help="speech model: base.en, small.en, large-v3-turbo… (see docs/GUIDE.md › Speech recognition)")
    ap.add_argument("--login", action="store_true", help="sign in with your Claude subscription")
    ap.add_argument("--hud", action="store_true", help="open the dashboard in your browser")
    ap.add_argument("--hud-port", type=int, default=int(os.getenv("JARVIS_HUD_PORT", "8765")))
    ap.add_argument("--no-auto", action="store_true", help="don't run automations (briefing, alerts, night shift…)")
    ap.add_argument("--install-login", action="store_true", help="start Jarvis automatically when you log in")
    ap.add_argument("--uninstall-login", action="store_true", help="stop starting Jarvis at login")
    ap.add_argument("--camera-test", action="store_true", help="take one webcam snapshot (asks macOS for camera access)")
    ap.add_argument("--echo-cancel", action=argparse.BooleanOptionalAction, default=None,
                    help="subtract what the Mac is playing from the mic (default: JARVIS_ECHO_CANCEL, off)")
    ap.add_argument("--screen-control", action=argparse.BooleanOptionalAction, default=None,
                    help="let Jarvis see the screen and, with approval, click and type (default: JARVIS_SCREEN_CONTROL, off)")
    ap.add_argument("--screen-test", action="store_true",
                    help="check screen control: permissions, a test screenshot, the on-screen border")
    ap.add_argument("--speech-test", type=int, nargs="?", const=3, metavar="ROUNDS",
                    help="speak a test paragraph a few times and report cut-outs (see data/speech.jsonl)")
    ap.add_argument("--echo-test", type=float, nargs="?", const=20, metavar="SECONDS",
                    help="record with music playing and compare raw vs echo-cancelled mic")
    args = ap.parse_args()

    if args.login:
        import claude_agent_sdk
        cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        os.execve(str(cli), [str(cli), "auth", "login", "--claudeai"], env)

    if args.camera_test:
        from .tools import vision
        try:
            print(vision.camera_test())
        except Exception as e:
            print(f"{YELLOW}{e}{RESET}")
        if not vision.enabled():
            print(f"{DIM}The camera tool is still off for Jarvis; add JARVIS_CAMERA=on to .env to turn it on.{RESET}")
        return

    if args.screen_test:
        from .tools import screen
        try:
            print(screen.screen_test(interactive=sys.stdin.isatty()))
        except Exception as e:
            print(f"{YELLOW}{e}{RESET}")
        return

    if args.screen_control is not None:
        from .tools import screen
        screen.set_enabled(args.screen_control)

    if args.speech_test:
        from . import tts
        from .echo import enabled_in_env
        if (enabled_in_env() if args.echo_cancel is None else args.echo_cancel):
            from .voice import Ears  # echo cancellation on: also watch the system-audio tap for dropouts
            Ears(args.whisper, aec=True)
        print(tts.speech_test(args.voice, rounds=args.speech_test))
        return

    if args.echo_test:
        from . import echo
        print(echo.echo_test(args.echo_test, whisper=args.whisper))
        return

    if args.install_login or args.uninstall_login:
        from . import login
        print(login.install() if args.install_login else login.uninstall())
        return

    if args.hud:
        from .hud import panels, server
        try:
            url = server.start(args.hud_port)
        except OSError:
            print(f"{YELLOW}Port {args.hud_port} is busy. Jarvis may already be running "
                  f"(dashboard at http://localhost:{args.hud_port}/).{RESET}")
            return
        panels.start()
        print(f"{DIM}HUD at {url}{RESET}")

        def open_dashboard():  # an already-open dashboard tab reconnects by itself; only open one if none did
            time.sleep(5)
            if not bus.has_viewers():
                subprocess.run(["open", url], check=False)
        threading.Thread(target=open_dashboard, daemon=True).start()

    mouth = Mouth(voice=args.voice, enabled=not args.mute)
    if not args.mute:
        from . import eleven
        if eleven.engine() == "eleven" and mouth.speaker is not None:
            print(f"{DIM}Voice: ElevenLabs {eleven.voice_id()} ({eleven.model_id()}), falls back to say -v {args.voice}{RESET}")
        else:
            print(f"{DIM}Voice: macOS say -v {args.voice}{RESET}")
    ears = None
    if not args.text:
        from .voice import Ears
        from .echo import enabled_in_env
        ears = Ears(args.whisper, aec=enabled_in_env() if args.echo_cancel is None else args.echo_cancel)
        if args.wake:
            ears.enable_wake_word()

    def on_tool(name: str, a: dict) -> None:
        print(f"{DIM}  ↳ {name} {a}{RESET}")
        bus.tool(name, a)
        if args.hud and name in REFRESH:
            from .hud import panels
            panels.refresh(REFRESH[name])

    remote = None  # the Discord bridge, if it's set up (started below)

    def confirm(question: str, spoken: str = "") -> bool:
        """Ask before something risky. A request that came from Discord is approved in Discord only (never
        by voice, the terminal or the HUD, never automatically). Otherwise see confirm_here."""
        from .discord_bridge import confirm_for_turn
        if tools.remote_turn() == "discord":
            print(f"\n{YELLOW}⚠  {question}{RESET}\n{DIM}(asked in Discord){RESET}")
            bus.tool("discord_approval", {"question": question[:300]})
            ok = confirm_for_turn(question, spoken, confirm_here, remote)
            print(f"{DIM}Discord approval: {'yes' if ok else 'no'}{RESET}")
            return ok
        return confirm_for_turn(question, spoken, confirm_here, remote)

    def confirm_here(question: str, spoken: str = "") -> bool:
        """Ask at the Mac. Answerable with y/n in the terminal, the HUD's buttons, or (in voice
        mode) out loud: see approval.py."""
        from . import approval
        print(f"\n{YELLOW}⚠  {question}{RESET}")
        aid = bus.request_approval(question)
        bus.set_state("approval")
        by_voice = ears is not None and not inp.typing and approval.enabled()
        ask = spoken or approval.spoken_question(question)
        where = " on the dashboard" if args.hud else " in the terminal"
        if by_voice:
            mouth.say(f"{ask} Say yes or no, or answer{where}.")
        else:
            mouth.say(f"{ask} I need your approval{where}.")
        print(f"{YELLOW}Approve? [y/N]{' (or say yes / no)' if by_voice else ''} {RESET}", end="", flush=True)
        asked = time.time()
        listener, voiced = None, {}
        if by_voice:
            def hear() -> None:
                voiced["ok"] = approval.listen(
                    ears, aid, bus, deadline=asked + approval.LISTEN_SECONDS, say=mouth.say,
                    log=lambda s: print(f"\n{DIM}{s}{RESET}", flush=True))
            listener = threading.Thread(target=hear, daemon=True)
            listener.start()
        try:
            while True:
                if by_voice and time.time() - asked > approval.LISTEN_SECONDS and bus.answer(aid, False):
                    print(f"no {DIM}(no answer, so I skipped it){RESET}")
                    return False
                if time.time() - asked > 120 and presence.idle_seconds() > 600 and bus.answer(aid, False):
                    print(f"no {DIM}(you seem to be away, so I skipped it){RESET}")
                    return False  # don't sit frozen while you're away; Claude is told it was declined
                ok = bus.answer_for(aid)
                if ok is not None:
                    if listener:
                        listener.join(timeout=10)  # let it finish (and free the mic) before Jarvis carries on
                    if voiced.get("ok") is None:  # voice answers print what was heard themselves
                        print(f"{'yes' if ok else 'no'} {DIM}(from dashboard){RESET}")
                    return ok
                if select.select([sys.stdin], [], [], 0.2)[0]:
                    ok = sys.stdin.readline().strip().lower() in {"y", "yes"}
                    if not bus.answer(aid, ok):
                        ok = bus.answer_for(aid)  # the dashboard or a spoken answer came first
                    return ok
        finally:
            if listener:  # it stops within a few seconds once answered; wait so it frees the mic first
                listener.join(timeout=10)
            bus.set_state("thinking")

    tools.set_confirm(confirm)
    from .hud import visuals
    visuals.set_speaker(mouth.say)  # present_visuals speaks each line in step with its HUD visual
    brain = Brain(on_tool=on_tool)
    brain_lock = threading.Lock()  # the voice loop and Discord take turns with the one brain
    inp = Input(args, ears)

    def handle_discord(text: str) -> str:
        """A message from the owner on Discord (runs on the bridge's worker thread): the same brain and
        tools as voice, with a text reply. Logged like any conversation, so conversation memory has it."""
        print(f"\n{DIM}you (discord):{RESET} {text}")
        bus.message("user", text, kind="discord")
        convo_memory.touch()  # (not presence.touch(): he's away from the Mac, so night shift etc. carry on)
        cmd = text.lower().strip(" .!?")
        if cmd in QUIT:
            reply = "I can only be shut down at the Mac. Everything else works from here."
        elif cmd in {"reset", "new conversation", "start over"}:
            convo_memory.catch_up_in_background(final=True)
            with brain_lock:
                brain.close()
            reply = "Conversation cleared."
        else:
            with brain_lock:
                tools.set_remote_turn("discord")
                try:
                    reply = brain.ask(text, typed=True, via="discord")
                except NotSignedIn:
                    reply = "I'm not signed in to Claude on the Mac. At the Mac, run: .venv/bin/python -m jarvis --login"
                except limits.UsageLimit as e:  # typed, so always answered: say when it'll work again
                    until = limits.hit(e) if e.fresh else limits.paused_until()
                    print(f"{YELLOW}Claude usage limit: {e.message or e}{RESET}")
                    reply = limits.limit_reply(until, first=e.fresh)
                except Exception as e:
                    print(f"{DIM}error: {e}{RESET}")
                    limits.log_error("error (discord)", f"{type(e).__name__}: {e}", f"message: {text[:200]}")
                    reply = "Something went wrong reaching Claude. The details are in data/errors.log on the Mac."
                    brain.close()  # reconnects on the next request
                finally:
                    tools.set_remote_turn(None)
            if is_quiet(reply):
                reply = "(I had nothing to add to that.)"
        print(f"{CYAN}jarvis (discord):{RESET} {reply}\n")
        bus.message("jarvis", reply, kind="discord")
        return reply

    from . import discord_bridge
    remote = discord_bridge.start_from_env(handle_discord, log=lambda s: print(f"{DIM}{s}{RESET}", flush=True),
                                           idle_seconds=presence.idle_seconds)
    if remote:
        bus.on_announce(remote.notify)  # night shift done, routines, alerts: DMed while you're away
        bus.on_owner_message(remote.send)  # messages you asked for (e.g. night shift results): always DMed

    def deliver() -> None:
        """Say queued announcements (briefing, alerts, routine results) and let the brain know about them."""
        while True:
            a = bus.next_announcement()
            if not a:
                return
            print(f"\n{CYAN}jarvis ({a['kind']}):{RESET} {a['text']}\n")
            brain.note(a["text"])
            previous = bus.state
            mouth.say(a["text"])
            address.get().open_window()  # so "yes, go ahead" works after "Want me to...?"
            bus.set_state(previous)

    def deliver_while_typing() -> None:  # in typing mode the mic is off, so it's safe to speak right away
        while True:
            time.sleep(0.5)
            if inp.at_keyboard and bus.has_announcement():
                deliver()
                print(f"{CYAN}›{RESET} ", end="", flush=True)
    threading.Thread(target=deliver_while_typing, daemon=True).start()

    if not args.no_auto:
        from .auto import scheduler
        scheduler.start()
    convo_memory.start()  # summarize whatever last session left behind, in the background

    print(f"{CYAN}JARVIS online.{RESET} " + (
        "Type a request." if args.text else
        'Say "Hey Jarvis" to begin.' if args.wake else
        'Say "Jarvis" in your request (strict name mode is on).' if address.get().enabled else
        "Just start talking.")
        + f" {DIM}('reset' clears the conversation, 'quit' exits){RESET}")
    mouth.say("Jarvis online.")

    while True:
        deliver()
        try:
            heard = inp.get()
        except (KeyboardInterrupt, EOFError):
            break
        if not heard:
            continue
        presence.touch()
        convo_memory.touch()  # back after a long break: summarize the previous conversation
        if inp.source != "keyboard":
            print(f"{DIM}you{' (hud)' if inp.source == 'hud' else ''}:{RESET} {heard}")
        bus.message("user", heard)
        cmd = heard.lower().strip(" .!?")
        if cmd in QUIT:
            break
        if cmd in {"reset", "new conversation", "start over"}:
            convo_memory.catch_up_in_background(final=True)  # keep a short note of what was cleared
            with brain_lock:
                brain.close()  # reconnects on the next request, by when that note is usually written
            print(f"{DIM}(conversation cleared){RESET}")
            continue

        bus.set_state("thinking")
        typed = inp.source != "voice"
        brain_lock.acquire()  # waits if a Discord request is being answered
        try:
            reply = brain.ask(heard, typed=typed)
        except NotSignedIn:
            print(f"{YELLOW}Not signed in. Run:  .venv/bin/python -m jarvis --login{RESET}")
            reply = "I'm not signed in to your Claude account yet. The command is in the terminal."
        except CLINotFoundError:
            reply = "I can't find Claude Code. Try reinstalling the requirements."
        except KeyboardInterrupt:
            print(f"{DIM}(interrupted){RESET}")
            brain.reset()
            continue
        except limits.UsageLimit as e:
            # Out of Claude usage: say so once with the reset time, then stay quiet (no request is even
            # sent) unless he says "Jarvis" or types. The conversation is kept, so no reset.
            if e.fresh:
                print(f"{YELLOW}Claude usage limit: {e.message or e}{RESET}")
            reply = limits.reply_for(e, heard, typed)
            if not reply:
                until = limits.paused_until()
                note = f"out of Claude usage until {limits.say_time(until)}" if until else "out of Claude usage"
                print(f"{DIM}jarvis: ({note}, staying quiet){RESET}\n")
                bus.message("jarvis", f"(stayed quiet: {note})", kind="limit")
                inp.fresh = False
                bus.set_state("idle")
                continue
        except Exception as e:
            print(f"{DIM}error: {e}{RESET}")
            reply = limits.on_error(e, heard, typed)  # logged to data/errors.log; "" = don't repeat it aloud
            brain.close()  # reconnects on the next request (reconnecting here could raise and end the loop)
            if not reply:
                bus.message("jarvis", "(stayed quiet: Claude failed again; see data/errors.log)", kind="error")
                inp.fresh = False
                bus.set_state("idle")
                continue
        finally:
            brain_lock.release()
        if is_quiet(reply):  # that wasn't meant for Jarvis (someone else, the TV…): say nothing, keep listening
            print(f"{DIM}jarvis: (not for me, staying quiet){RESET}\n")
            bus.message("jarvis", "(stayed quiet: that didn't sound like it was for me)", kind="ignored")
            inp.fresh = False  # no "listening" chime either
            bus.set_state("idle")
            continue
        print(f"{CYAN}jarvis:{RESET} {reply}\n")
        bus.message("jarvis", reply)
        mouth.say(reply)
        address.get().open_window()  # with JARVIS_ADDRESS=name, answer back without repeating "Jarvis"
        bus.set_state("idle")

    if remote:
        remote.stop()
    with brain_lock:
        brain.close()
    saving = convo_memory.save_on_quit()  # summarize this conversation while saying goodbye
    print(f"{CYAN}Goodbye.{RESET}")
    mouth.say("Goodbye.")
    if saving:
        print(f"{DIM}(saving a short note of this conversation for next time; Ctrl-C skips){RESET}")
        try:
            saving.join(timeout=convo_memory.QUIT_TIMEOUT)
        except KeyboardInterrupt:
            pass  # the log is still there; the next startup summarizes it


class KeyWatch:
    """While active, notices keypresses without waiting for Enter."""

    def __init__(self):
        self.fd, self.key = None, ""

    def __enter__(self):
        if sys.stdin.isatty():
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def pressed(self) -> bool:
        if self.fd is None or not select.select([self.fd], [], [], 0)[0]:
            return False
        self.key = os.read(self.fd, 64).decode(errors="ignore")
        return True


class Input:
    """Voice mode keeps listening after every reply. Any key switches to typing, which stays on
    until you press Enter on an empty line."""

    def __init__(self, args, ears):
        self.args, self.ears = args, ears
        self.typing = ears is None
        self.prefill = ""
        self.fresh = True  # chime and show the hint when (re)starting to listen
        self.source = "voice"
        self.at_keyboard = False  # True while waiting for a typed line

    def get(self) -> str:
        cmd = bus.next_command()
        if cmd:
            self.source = "hud"
            return cmd
        if not self.typing:
            self.source = "voice"
            return self._listen()
        self.source = "keyboard"
        bus.set_state("typing")
        text = self._type()
        if text or self.ears is None:
            return text
        self.typing, self.fresh = False, True  # empty Enter: back to listening
        return ""

    def _type(self) -> str:
        prompt = f"{CYAN}›{RESET} "
        pre, self.prefill = self.prefill, ""
        if pre and sys.stdin.isatty():
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            quiet = old[:]
            quiet[3] &= ~termios.ECHO
            try:  # hand the key back to the terminal as if it were typed, so it stays editable
                termios.tcsetattr(fd, termios.TCSANOW, quiet)
                for ch in pre.encode():
                    fcntl.ioctl(fd, termios.TIOCSTI, bytes([ch]))
                pre = ""
            except OSError:
                pass
            finally:
                termios.tcsetattr(fd, termios.TCSANOW, old)
        self.at_keyboard = True
        try:
            return (pre + input(prompt + pre)).strip()
        finally:
            self.at_keyboard = False

    def _listen(self) -> str:
        hint = f"{DIM}(press any key to type instead){RESET}"
        stop = lambda: keys.pressed() or bus.has_command() or bus.has_announcement()  # noqa: E731
        with KeyWatch() as keys:
            if self.args.wake:
                bus.set_state("waiting")
                if self.fresh:
                    print(f'{DIM}waiting for "Hey Jarvis"…{RESET} {hint}', flush=True)
                if not self.ears.wait_for_wake_word(stop=stop):
                    return self._stopped(keys.key)
                chime()
                print(f"{DIM}listening…{RESET}", flush=True)
                bus.set_state("listening")
                audio = self.ears.record(start_timeout=6, stop=stop)
            else:
                bus.set_state("listening")
                if self.fresh:
                    chime()
                    print(f"{DIM}listening…{RESET} {hint}", flush=True)
                audio = self.ears.record(stop=stop)
        if audio is None:
            return self._stopped(keys.key)
        bus.set_state("transcribing")
        from .identity import gate as id_gate
        gate = id_gate.get()
        check = gate.start(audio) if gate.enabled and audio.size else None  # runs alongside Whisper
        text = self.ears.transcribe(audio)
        if text and not self.args.wake:  # JARVIS_ADDRESS=name: must say "Jarvis" (off by default)
            from . import address
            verdict = address.get().check(text)
            if not verdict.allow:  # TV, music, side conversations: dropped here, never sent to Claude
                print(f"{DIM}(ignored \"{text}\": {verdict.describe()}){RESET}", flush=True)
                bus.message("user", text)
                bus.message("jarvis", '(stayed quiet: no "Jarvis", so not for me)', kind="ignored")
                self.fresh = False
                return ""
        if check is not None and text:
            decision = check.result()
            if not decision.allow:  # not an enrolled voice/face: drop it before it reaches Claude
                print(f"{DIM}(ignored \"{text}\": {decision.describe()}){RESET}", flush=True)
                bus.message("user", text)
                bus.message("jarvis", "(stayed quiet: not a voice or face I know)", kind="ignored")
                self.fresh = False
                return ""
        self.fresh = bool(text)  # after background noise, keep listening quietly
        return text

    def _stopped(self, key: str) -> str:
        if bus.has_command() or bus.has_announcement():  # the HUD or an automation interrupted listening
            self.fresh = True
            return ""
        return self._switch_to_typing(key)

    def _switch_to_typing(self, key: str) -> str:
        self.typing = True
        if not key.startswith("\x1b"):  # ignore Esc and arrow keys
            self.prefill = "".join(c for c in key if c.isprintable())
        print(f"{YELLOW}listening off{RESET} {DIM}– type a message, or press Enter on an empty line to listen again{RESET}")
        return ""


if __name__ == "__main__":
    sys.exit(main())
