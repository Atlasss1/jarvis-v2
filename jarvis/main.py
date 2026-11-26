"""Jarvis entry point.

    python -m jarvis            # voice: keeps listening after each reply; any key switches to typing
    python -m jarvis --wake     # same, but each request starts with "Hey Jarvis"
    python -m jarvis --text     # type instead of talk (replies still spoken; add --mute to silence)
    python -m jarvis --hud      # also open the full-screen dashboard in your browser
"""
from __future__ import annotations

import argparse
import fcntl
import os
import select
import subprocess
import sys
import termios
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

from . import tools  # noqa: E402
from .brain import Brain, NotSignedIn  # noqa: E402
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
    ap.add_argument("--whisper", default=os.getenv("JARVIS_WHISPER", "base.en"), help="tiny.en/base.en/small.en")
    ap.add_argument("--login", action="store_true", help="sign in with your Claude subscription")
    ap.add_argument("--hud", action="store_true", help="open the dashboard in your browser")
    ap.add_argument("--hud-port", type=int, default=int(os.getenv("JARVIS_HUD_PORT", "8765")))
    args = ap.parse_args()

    if args.login:
        import claude_agent_sdk
        cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        os.execve(str(cli), [str(cli), "auth", "login", "--claudeai"], env)

    if args.hud:
        from .hud import panels, server
        url = server.start(args.hud_port)
        panels.start()
        subprocess.run(["open", url], check=False)
        print(f"{DIM}HUD at {url}{RESET}")

    mouth = Mouth(voice=args.voice, enabled=not args.mute)
    ears = None
    if not args.text:
        from .voice import Ears
        ears = Ears(args.whisper)
        if args.wake:
            ears.enable_wake_word()

    def on_tool(name: str, a: dict) -> None:
        print(f"{DIM}  ↳ {name} {a}{RESET}")
        bus.tool(name, a)
        if args.hud and name in REFRESH:
            from .hud import panels
            panels.refresh(REFRESH[name])

    def confirm(question: str) -> bool:
        """Ask before something risky. Answerable with y/n in the terminal or the HUD's buttons."""
        print(f"\n{YELLOW}⚠  {question}{RESET}")
        aid = bus.request_approval(question)
        bus.set_state("approval")
        mouth.say("I need your approval" + (" on the dashboard." if args.hud else " in the terminal."))
        print(f"{YELLOW}Approve? [y/N] {RESET}", end="", flush=True)
        try:
            while True:
                ok = bus.answer_for(aid)
                if ok is not None:
                    print(f"{'yes' if ok else 'no'} {DIM}(from dashboard){RESET}")
                    return ok
                if select.select([sys.stdin], [], [], 0.2)[0]:
                    ok = sys.stdin.readline().strip().lower() in {"y", "yes"}
                    if bus.answer(aid, ok):
                        return ok
                    return bus.answer_for(aid)  # the dashboard answered first
        finally:
            bus.set_state("thinking")

    tools.set_confirm(confirm)
    brain = Brain(on_tool=on_tool)

    print(f"{CYAN}JARVIS online.{RESET} " + (
        "Type a request." if args.text else
        'Say "Hey Jarvis" to begin.' if args.wake else "Just start talking.")
        + f" {DIM}('reset' clears the conversation, 'quit' exits){RESET}")
    mouth.say("Jarvis online.")
    inp = Input(args, ears)

    while True:
        try:
            heard = inp.get()
        except (KeyboardInterrupt, EOFError):
            break
        if not heard:
            continue
        if inp.source != "keyboard":
            print(f"{DIM}you{' (hud)' if inp.source == 'hud' else ''}:{RESET} {heard}")
        bus.message("user", heard)
        cmd = heard.lower().strip(" .!?")
        if cmd in QUIT:
            break
        if cmd in {"reset", "new conversation", "start over"}:
            brain.reset()
            print(f"{DIM}(conversation cleared){RESET}")
            continue

        bus.set_state("thinking")
        try:
            reply = brain.ask(heard)
        except NotSignedIn:
            print(f"{YELLOW}Not signed in. Run:  .venv/bin/python -m jarvis --login{RESET}")
            reply = "I'm not signed in to your Claude account yet. The command is in the terminal."
        except CLINotFoundError:
            reply = "I can't find Claude Code. Try reinstalling the requirements."
        except KeyboardInterrupt:
            print(f"{DIM}(interrupted){RESET}")
            brain.reset()
            continue
        except Exception as e:
            print(f"{DIM}error: {e}{RESET}")
            reply = "Something went wrong reaching Claude. Details are in the terminal."
            brain.reset()
        print(f"{CYAN}jarvis:{RESET} {reply}\n")
        bus.message("jarvis", reply)
        mouth.say(reply)
        bus.set_state("idle")

    brain.close()
    print(f"{CYAN}Goodbye.{RESET}")
    mouth.say("Goodbye.")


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
        return (pre + input(prompt + pre)).strip()

    def _listen(self) -> str:
        hint = f"{DIM}(press any key to type instead){RESET}"
        stop = lambda: keys.pressed() or bus.has_command()  # noqa: E731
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
        text = self.ears.transcribe(audio)
        self.fresh = bool(text)  # after background noise, keep listening quietly
        return text

    def _stopped(self, key: str) -> str:
        if bus.has_command():  # a command typed into the HUD interrupted listening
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
