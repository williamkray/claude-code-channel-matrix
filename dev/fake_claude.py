#!/usr/bin/env python3
"""Fake `claude` for the claude-matrix dev harness (stdlib only, raw tty).

Draws a Claude-Code-like screen (input box between two rules, footer, spinner, agent rows, dialogs,
trust and dev-channels prompts) so claude-matrix's pane classifier and lifecycle code can be exercised
without the real claude. Typed commands:
  busy N | agent N | dialog | crash RC | hang | /exit | /clear | /compact [x] | /cost | /context | <text>
Control file $FAKE_CLAUDE_STATE/ctl.json (re-read on use): {"exit_delay": s, "start_delay": s, "trust_prompt": bool}.
Every start appends the argv to $FAKE_CLAUDE_STATE/argv/<project>.log and writes env var NAMES to env/<project>.env.
"""
import fcntl
import hashlib
import json
import os
import select
import signal
import struct
import sys
import termios
import time
import tty

STATE = os.environ.get("FAKE_CLAUDE_STATE") or ""
CWD = os.getcwd()
NAME = os.path.basename(CWD)
DEV_FLAG = "--dangerously-load-development-channels"


def ctl():
    try:
        with open(os.path.join(STATE, "ctl.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def record_start():
    if not STATE:
        return
    for d in ("argv", "env"):
        os.makedirs(os.path.join(STATE, d), exist_ok=True)
    with open(os.path.join(STATE, "argv", NAME + ".log"), "a") as f:
        f.write(json.dumps({"ts": time.time(), "pid": os.getpid(), "cwd": CWD, "argv": ["claude"] + sys.argv[1:]}) + "\n")
    with open(os.path.join(STATE, "env", NAME + ".env"), "w") as f:
        f.write("\n".join(sorted(os.environ)) + "\n")


def trusted():
    try:
        return CWD in open(os.path.join(STATE, "trusted")).read().split("\n")
    except OSError:
        return False


def trust():
    with open(os.path.join(STATE, "trusted"), "a") as f:
        f.write(CWD + "\n")


def size():
    try:
        r, c = struct.unpack("hhhh", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))[:2]
        return max(r, 10), max(c, 40)
    except OSError:
        return 40, 120


class Fake:
    def __init__(self):
        self.stage = "main"
        self.inbuf = ""
        self.transcript = []
        self.busy_until = 0.0
        self.busy_start = 0.0
        self.agent_until = 0.0
        self.agent_start = 0.0
        self.dialog = False
        self.queue = []
        self.exit_at = None
        self.ctrlc = 0.0
        self.dirty = True
        self.last_draw = 0.0
        self.banner()

    def banner(self):
        self.transcript = ["\x1b[94m●\x1b[0m Claude Code (fake) in " + CWD,
                           "  Channels (experimental): plugin:matrix@inline  (listening)"]

    # ---- screens -------------------------------------------------------
    def prompt_screen(self):
        if self.stage == "trust":
            return ["", " Accessing workspace:", "", " " + CWD, "",
                    " Quick safety check: Is this a project you created or one you trust?", "",
                    " \x1b[36m❯ 1. Yes, I trust this folder\x1b[0m", "   2. No, exit", "",
                    " \x1b[2mEnter to confirm · Esc to cancel\x1b[0m"]
        return ["", " \x1b[93mWARNING: Loading development channels\x1b[0m", "",
                " --dangerously-load-development-channels is for local channel development only.", "",
                " Channels: plugin:matrix@inline", "",
                " \x1b[36m❯ 1. I am using this for local development\x1b[0m", "   2. Exit", "",
                " \x1b[2mEnter to confirm · Esc to cancel\x1b[0m"]

    def draw(self):
        rows, cols = size()
        now = time.monotonic()
        if self.stage != "main":
            lines = self.prompt_screen()
        else:
            busy = now < self.busy_until
            agent = now < self.agent_until
            rule = "\x1b[37m" + "─" * cols + "\x1b[0m"
            lines = list(self.transcript[-(rows - 12):])
            lines.append("")
            if busy:
                el = int(now - self.busy_start)
                lines.append(f"\x1b[91m✻ Working…\x1b[39m \x1b[2m\x1b[37m({el}s · ↓ 3.1k tokens · esc to interrupt)\x1b[0m")
                lines.append("")
            if self.dialog:
                lines += ["╭" + "─" * 50 + "╮",
                          "│ Bash command" + " " * 37 + "│",
                          "│   rm -rf placeholder" + " " * 31 + "│",
                          "│ Do you want to proceed?" + " " * 26 + "│",
                          "│ \x1b[36m❯ 1. Yes\x1b[0m" + " " * 38 + "│",
                          "│   2. No, and tell Claude what to do differently" + " " * 4 + "│",
                          "╰" + "─" * 50 + "╯",
                          "  \x1b[2mEsc to cancel\x1b[0m"]
            else:
                lines.append(rule)
                w = max(cols - 4, 10)
                text = self.inbuf
                if not text:
                    lines.append("\x1b[2m❯ \x1b[0m")
                else:
                    chunks = [text[i:i + w] for i in range(0, len(text), w)] or [""]
                    chunks[-1] += "\x1b[7m \x1b[27m"
                    lines.append("\x1b[0m❯ " + chunks[0])
                    lines += ["  " + c for c in chunks[1:]]
                lines.append(rule)
                if self.inbuf.startswith("/") and " " not in self.inbuf:
                    for cmd, desc in (("/clear", "Clear conversation history"), ("/compact", "Compact conversation"),
                                      ("/context", "Show context usage"), ("/cost", "Show cost")):
                        if cmd.startswith(self.inbuf):
                            lines.append(f"  \x1b[94m{cmd:<12}\x1b[0m \x1b[2m{desc}\x1b[0m")
                else:
                    extra = ""
                    if busy or agent:
                        extra = " · esc to interrupt" if busy else ""
                    if agent:
                        extra += " · ↓ to manage"
                    lines.append("  \x1b[2m[user@ ] (main) ▶\x1b[0m")
                    lines.append("  \x1b[93m⏵⏵ auto mode on \x1b[2m\x1b[37m(shift+tab to cycle)" + extra + "\x1b[0m")
                    if agent:
                        el = int(now - self.agent_start)
                        lines.append("")
                        lines.append("  \x1b[1m● main\x1b[0m")
                        lines.append(f"  \x1b[2m\x1b[37m◯ general-purpose  Patching placeholder… {el // 60}m {el % 60:02d}s · ↓ {131.4 + el / 10:.1f}k tokens\x1b[0m")
        lines = lines[-rows:]
        pad = [""] * (rows - len(lines))
        frame = "\x1b[H" + "\r\n".join(l + "\x1b[K" for l in pad + lines) + "\x1b[J"
        os.write(1, frame.encode())
        self.last_draw = time.monotonic()
        self.dirty = False

    # ---- behaviour -----------------------------------------------------
    def say(self, *lines):
        self.transcript.extend(lines)

    def submit(self):
        text, self.inbuf = self.inbuf.strip(), ""
        if self.stage != "main":
            self.advance()
            return
        if self.dialog:
            self.dialog = False
            self.say("(permission granted)")
            return
        if not text:
            return
        if time.monotonic() < self.busy_until:
            self.queue.append(text)
            return
        self.run(text)

    def advance(self):
        if self.stage == "trust":
            trust()
            self.stage = "dev" if DEV_FLAG in sys.argv else "main"
        else:
            self.stage = "main"
        self.dirty = True

    def run(self, text):
        self.say("\x1b[2m> " + text + "\x1b[0m")
        w = text.split()
        c = w[0] if w else ""
        if text == "/exit":
            self.say("Goodbye!")
            self.exit_at = time.monotonic() + float(ctl().get("exit_delay", 0))
        elif c == "/clear":
            self.banner()
            self.say("(cleared)")
        elif c == "/compact":
            self.say("(compacted)")
        elif c == "/cost":
            self.say("Total cost: $0.00")
        elif c == "/context":
            self.say("Context: 1% used")
        elif c == "busy" and len(w) == 2 and w[1].isdigit():
            self.busy_start = time.monotonic()
            self.busy_until = self.busy_start + int(w[1])
        elif c == "agent" and len(w) == 2 and w[1].isdigit():
            self.agent_start = time.monotonic()
            self.agent_until = self.agent_start + int(w[1])
        elif text == "dialog":
            self.dialog = True
        elif c == "crash" and len(w) == 2 and w[1].isdigit():
            finish(int(w[1]))
        elif text == "hang":
            os.write(1, b"\x1b[2J")
            while True:
                time.sleep(3600)
        else:
            self.say("received: " + text)
        self.dirty = True

    def keys(self, data):
        s = data.decode("utf-8", "replace")
        i = 0
        while i < len(s):
            ch = s[i]
            i += 1
            if ch == "\x1b":
                if i < len(s) and s[i] in "[O":
                    i += 1
                    while i < len(s) and not ("@" <= s[i] <= "~"):
                        i += 1
                    i += 1
                else:
                    self.esc()
                continue
            if ch in "\r\n":
                self.submit()
            elif ch in "\x7f\x08":
                self.inbuf = self.inbuf[:-1]
            elif ch == "\x15":
                self.inbuf = ""
            elif ch == "\x03":
                now = time.monotonic()
                if now - self.ctrlc < 2:
                    finish(130)
                self.ctrlc = now
                self.say("Press Ctrl-C again to exit")
            elif ch.isprintable():
                if self.dialog and ch in "12yn":
                    self.dialog = False
                    self.say("(permission " + ("granted)" if ch in "1y" else "denied)"))
                elif self.stage != "main":
                    pass
                else:
                    self.inbuf += ch
        self.dirty = True

    def esc(self):
        self.busy_until = 0.0
        self.dialog = False
        self.inbuf = ""

    def tick(self):
        now = time.monotonic()
        if self.exit_at is not None and now >= self.exit_at:
            finish(0)
        if self.queue and now >= self.busy_until:
            self.run(self.queue.pop(0))
        if now - self.last_draw >= 1.0 and (now < self.busy_until or now < self.agent_until):
            self.dirty = True
        if now >= self.busy_until and self.busy_until:
            self.busy_until = 0.0
            self.dirty = True
        if now >= self.agent_until and self.agent_until:
            self.agent_until = 0.0
            self.dirty = True


OLD = None


def restore():
    if OLD is not None:
        try:
            termios.tcsetattr(0, termios.TCSADRAIN, OLD)
        except termios.error:
            pass
        os.write(1, b"\x1b[?25h\r\n")


def finish(rc):
    restore()
    os._exit(rc)


def on_signal(sig, _frame):
    restore()
    signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)  # keep the 128+n exit status a real kill would give


def main():
    global OLD
    record_start()
    delay = float(ctl().get("start_delay", 0))
    if delay:
        time.sleep(delay)
    f = Fake()
    if ctl().get("trust_prompt") and not trusted():
        f.stage = "trust"
    elif DEV_FLAG in sys.argv:
        f.stage = "dev"
    if os.isatty(0):
        OLD = termios.tcgetattr(0)
        tty.setraw(0)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, on_signal)
    signal.signal(signal.SIGWINCH, lambda *_: setattr(f, "dirty", True))
    while True:
        try:
            r, _, _ = select.select([0], [], [], 0.2)
        except InterruptedError:
            continue
        if r:
            data = os.read(0, 4096)
            if not data:
                finish(129)
            f.keys(data)
        f.tick()
        if f.dirty:
            f.draw()


if __name__ == "__main__":
    main()
