"""Unit tests for bin/claude-matrix (stdlib unittest). Run: python3 -m unittest -v tests.test_claude_matrix

Nothing here may touch real tmux or the real state dir: the base class swaps `cm.tmux` for a recording fake,
points every state path at a temp dir, fake-ifies /proc, and fails the test if CHANNELS_DIR is the real one.
"""
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "claude-matrix"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
_loader = importlib.machinery.SourceFileLoader("cm", str(SCRIPT))
cm = importlib.util.module_from_spec(importlib.util.spec_from_loader("cm", _loader))
_loader.exec_module(cm)
REAL_DIR = (Path.home() / ".claude/channels/matrix").resolve()
ORIG_SLEEP = time.sleep
ORIG_TMUX = cm.tmux  # the real wrapper (tests only ever run it with subprocess.run patched)
ORIG_RESTART_SESSION = cm.restart_session
ORIG_HANDLE_COMMAND = cm.handle_command
ORIG_CAPTURE_PANE = cm.capture_pane

E = "\x1b"
R = "\u2500" * 40


def screen(inp, below="  ? for shortcuts", extra="", mid=""):
    return f"{E}[39m● hello{extra}\n{mid}{E}[37m{R}{E}[39m\n{E}[39m\u276f\u00a0{inp}\n{E}[37m{R}\n{below}\n"


def dim(t):
    return f"{E}[2m{t}{E}[0m"


class CP:
    def __init__(self, out="", rc=0, err=""):
        self.stdout, self.returncode, self.stderr = out, rc, err


class FakeTmux:
    """Recording replacement for cm.tmux. handlers: {first_arg: callable(args) -> CP | CP}."""

    def __init__(self):
        self.calls, self.handlers = [], {}

    def __call__(self, *a, check=True):
        self.calls.append(a)
        h = self.handlers.get(a[0])
        if callable(h):
            return h(a)
        return h if h is not None else CP("")

    def sent(self):
        return [c for c in self.calls if c[0] == "send-keys"]


def run_out(fn, *args):
    """Call fn(*args), capture stdout/stderr, return (out, err, exit_code|None)."""
    out, err = io.StringIO(), io.StringIO()
    code = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            fn(*args)
        except SystemExit as e:
            code = e.code
    return out.getvalue(), err.getvalue(), code


def rmtree_later(case, path):
    case.addCleanup(lambda: shutil.rmtree(path, ignore_errors=True))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cmtest-")).resolve()
        rmtree_later(self, self.tmp)
        self.chan = self.tmp / "channels"
        self.chan.mkdir()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CLAUDE_MATRIX_", "MATRIX_")) and k != "TMUX"}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        for name, val in {
            "CHANNELS_DIR": self.chan, "REGISTRY_FILE": self.chan / "registry.json",
            "ROOMS_FILE": self.chan / "rooms.json", "CONTROL_FILE": self.chan / "control.json",
            "SELF_LOG": self.chan / "restart-self.log", "RESTART_LOG": self.chan / "restart.log",
            "PROC": self.tmp / "proc",
        }.items():
            self.patch(cm, name, val)
        (self.tmp / "proc").mkdir()
        self.tmux = FakeTmux()
        self.patch(cm, "tmux", self.tmux)
        self.assertNotEqual(cm.CHANNELS_DIR.resolve(), REAL_DIR, "tests must never use the real state dir")
        self.assertNotIn(str(Path.home() / ".claude"), str(cm.REGISTRY_FILE))

    def patch(self, obj, name, val):
        q = mock.patch.object(obj, name, val)
        q.start()
        self.addCleanup(q.stop)
        return val

    def mkproc(self, pid, ppid, cmd=b"x", cwd=None):
        d = cm.PROC / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(f"{pid} (a b) S {ppid} 0 " + " ".join("0" for _ in range(30)))
        (d / "cmdline").write_bytes(cmd)
        if cwd:
            os.symlink(cwd, d / "cwd")

    def session_proc(self, pid, ppid, cwd):
        self.mkproc(pid, ppid, b"claude\0" + cm.DEV_FLAG + b"\0plugin:x\0", cwd)


class TestGuardBase(Base):
    def test_isolation_of_tests(self):
        self.assertTrue(str(cm.CHANNELS_DIR).startswith(tempfile.gettempdir()))
        cm.tmux("list-panes")
        self.assertEqual(self.tmux.calls, [("list-panes",)])  # went to the fake, not a real tmux


# ---------------------------------------------------------------- models
class TestModel(unittest.TestCase):
    def test_valid(self):
        for m in ("sonnet", "opus", "haiku", "opusplan", "default", "sonnet[1m]", "claude-sonnet-4-5",
                  "claude-opus-4.1[1m]", "claude-3-5-haiku-20241022"):
            self.assertTrue(cm.valid_model(m), m)

    def test_invalid(self):
        for m in ("Opus", "claude-", "claude_x", "-opus", "opus --x", "claude-x\n", "claude-" + "a" * 61, "",
                  "default[1m]x", "opus;rm", "$(x)", "../x", "--dangerously-skip-permissions", None):
            self.assertFalse(cm.valid_model(m), m)

    def test_model_of(self):
        self.assertEqual(cm.model_of(["--model", "opus"]), "opus")
        self.assertEqual(cm.model_of(["--model=haiku", "-x"]), "haiku")
        self.assertEqual(cm.model_of(["--model", "a", "--model", "b"]), "b")
        self.assertIsNone(cm.model_of(["--verbose"]))
        self.assertIsNone(cm.model_of(["--model"]))

    def test_with_model(self):
        self.assertEqual(cm.with_model(["--x", "--model", "a", "--y"], "opus"), ["--x", "--y", "--model", "opus"])
        self.assertEqual(cm.with_model(["--model=a", "--x"], "opus"), ["--x", "--model", "opus"])
        self.assertEqual(cm.with_model(["--model", "a", "--model", "b"], "opus"), ["--model", "opus"])
        once = cm.with_model(["--x"], "opus")
        self.assertEqual(cm.with_model(once, "opus"), once)
        self.assertEqual(cm.with_model(["--x", "--model", "a"], "default"), ["--x"])
        self.assertEqual(cm.with_model([], "default"), [])

    def test_valid_name(self):
        for n in ("alpha", "a.b", "my-proj", "x" * 100):
            self.assertTrue(cm.valid_name(n), n)
        for n in ("", "/x", "a/b", "~x", ".x", "..", "-x", "x" * 101, "a b", "a\x1bb"):
            self.assertFalse(cm.valid_name(n), n)


# ---------------------------------------------------------------- command parsing
class TestCommandArgv(unittest.TestCase):
    A = staticmethod(cm.command_argv)

    def test_happy(self):
        A = self.A
        self.assertEqual(A("status", []), ["status"])
        self.assertEqual(A("up", []), ["up"])
        self.assertEqual(A("up", ["a"]), ["up", "a"])
        self.assertEqual(A("restart", ["a", "--wait", "--model", "opus"]), ["restart", "a", "--wait", "--model", "opus"])
        self.assertEqual(A("restart", ["--model", "opus", "a"]), ["restart", "a", "--model", "opus"])
        self.assertEqual(A("restart-all", ["--model", "haiku", "--wait"]), ["restart-all", "--wait", "--model", "haiku"])
        self.assertEqual(A("restart-all", []), ["restart-all"])
        self.assertEqual(A("model", ["a", "opus"]), ["model", "a", "opus"])
        self.assertEqual(A("model", ["all", "opus", "--wait"]), ["model", "--all", "opus", "--wait"])
        self.assertEqual(A("clear", ["a", "--wait"]), ["clear", "a", "--wait"])
        self.assertEqual(A("tail", ["a"]), ["tail", "a"])
        self.assertEqual(A("tail", ["a", "40"]), ["tail", "a", "40"])
        self.assertEqual(A("logs", []), ["logs"])
        for w in ("daemon", "restart", "alpha"):
            self.assertEqual(A("logs", [w]), ["logs", w])
        self.assertEqual(A("send", ["a", "/compact", "keep", "notes"]), ["send", "a", "/compact keep notes"])
        self.assertEqual(A("pause", ["a"]), ["pause", "a"])
        self.assertEqual(A("resume", ["a"]), ["resume", "a"])
        self.assertEqual(A("stop", ["a"]), ["stop", "a"])
        self.assertEqual(A("spawn", ["vaycay", "fix", "the", "bug"]), ["spawn", "vaycay", "--prompt", "fix the bug"])
        self.assertEqual(A("spawn", ["--create", "/x/y", "go"]), ["spawn", "/x/y", "--create", "--prompt", "go"])

    def assertErr(self, cmd, argv):
        r = self.A(cmd, argv)
        self.assertIsInstance(r, str, (cmd, argv, r))

    def test_arity_and_flags(self):
        for cmd, argv in [("status", ["x"]), ("up", ["a", "b"]), ("up", ["-x"]), ("restart", []),
                          ("restart", ["a", "b"]), ("restart", ["a", "--bogus"]), ("restart", ["a", "--model"]),
                          ("restart", ["-x"]), ("restart-all", ["a"]), ("restart-all", ["--model"]),
                          ("model", ["a"]), ("model", ["a", "opus", "x"]), ("model", ["a", "opus", "--x"]),
                          ("clear", []), ("clear", ["a", "--model", "opus"]), ("tail", []),
                          ("tail", ["a", "1", "2"]), ("logs", ["a", "b"]), ("send", ["a"]), ("send", []),
                          ("pause", []), ("pause", ["a", "b"]), ("stop", []), ("bogus", []),
                          ("restart", ["a", "--wait", "--wait"])]:
            self.assertErr(cmd, argv)

    def test_restart_dashdash_rejected(self):
        self.assertErr("restart", ["a", "--", "foo"])
        self.assertErr("restart-all", ["--", "foo"])

    def test_injection_values(self):
        bad = ["opus;rm", "--dangerously-skip-permissions", "claude-x y", "$(x)", "../x", "", "a" * 80, "Opus", "opus --x"]
        for b in bad:
            self.assertErr("model", ["a", b])
            self.assertErr("restart", ["a", "--model", b])
            self.assertErr("restart-all", ["--model", b])

    def test_tail_n(self):
        for n in ("0", "201", "abc", "-1", "1.5", "٣"):
            self.assertErr("tail", ["a", n])
        for n in ("1", "40", "200"):
            self.assertEqual(self.A("tail", ["a", n]), ["tail", "a", n])

    def test_bad_names_all_target_commands(self):
        for cmd in ("restart", "stop", "pause", "resume", "clear", "tail", "logs", "up"):
            for n in ("/etc", "~x", ".x", "..", "-x", "a/b", "x" * 101):
                self.assertErr(cmd, [n])
        for n in ("/etc", "~x", ".x"):
            self.assertErr("model", [n, "opus"])
            self.assertErr("send", [n, "/clear"])

    def test_send_validation_in_argv(self):
        for t in (["plain", "text"], ["/exit"], ["!ls"], ["#x"], ["@x"], ["?x"], ["&x"], ["/clear", "x"], ["/CLEAR"]):
            self.assertErr("send", ["a", *t])
        self.assertEqual(self.A("send", ["a", "/clear"]), ["send", "a", "/clear"])

    def test_spawn(self):
        self.assertErr("spawn", ["--create", "rel"])
        self.assertErr("spawn", ["--force", "a"])
        self.assertErr("spawn", [])

    def test_model_all_literal(self):
        self.assertErr("model", ["--all", "opus"])  # '--all' typed by the user is just an unknown option

    def test_parse_command(self):
        P = cm.parse_command
        self.assertEqual(P("!spawn vaycay --create  hello world"), ("spawn", ["vaycay", "--create", "hello", "world"]))
        self.assertIsNone(P("hi"))
        self.assertIsNone(P("!"))
        self.assertEqual(P("!STATUS"), ("status", []))

    def test_command_sets(self):
        self.assertTrue({"model", "clear", "spawn", "restart", "restart-all", "up"} <= cm.LONG_CMDS)
        self.assertEqual(cm.LIFECYCLE_CMDS, cm.LONG_CMDS | {"stop"})
        for inline in ("status", "help", "tail", "logs", "pause", "resume", "send"):
            self.assertNotIn(inline, cm.LIFECYCLE_CMDS)

    def test_help_lists_everything(self):
        for c in ("!status", "!model", "!restart", "!restart-all", "!clear", "!send", "!tail", "!logs", "!pause",
                  "!resume", "!stop", "!up", "!spawn", "!help"):
            self.assertIn(c, cm.HELP)


class TestParseLifecycle(unittest.TestCase):
    def test_compat(self):
        PL = cm.parse_lifecycle
        self.assertEqual(PL(["a"], True, "r"), ("a", False, None, False))
        self.assertEqual(PL(["a", "--", "x"], True, "r")[2], ["x"])
        self.assertEqual(PL(["a", "--"], True, "r")[2], [])
        self.assertEqual(PL(["--wait", "--detach", "--"], False, "r"), (None, True, [], True))

    def test_model(self):
        PM = cm.parse_lifecycle_model
        self.assertEqual(PM(["a", "--model", "opus", "--wait"], True, "restart"), ("a", True, None, False, "opus"))
        self.assertEqual(PM(["--model", "opus"], False, "restart-all"), (None, False, None, False, "opus"))
        # --model after a bare "--" belongs to claude, not to us
        self.assertEqual(PM(["a", "--", "--model", "x"], True, "restart"), ("a", False, ["--model", "x"], False, None))
        for bad in (["a", "--model", "Opus"], ["a", "--model"], ["a", "--model", "opus", "--", "x"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                PM(bad, True, "restart")


# ---------------------------------------------------------------- send text
class TestValidateSend(unittest.TestCase):
    V = staticmethod(cm.validate_send_text)

    def test_ok(self):
        for t in ("/clear", "/cost", "/context", "/compact", "/compact keep the api notes", "/compact " + "x" * 189):
            self.assertIsNone(self.V(t), t)

    def test_rejected(self):
        for t in ("", " /clear", "/compact " + "x" * 192, "/clear\n", "/clear\r", "/clear\x1b", "/clear\x00", "/clear\x7f",
                  "/clear\x85", "/clear\u2028", "/clear\u2029", "!ls", "#x", "@x", "?x", "&x", "hello", "/exit", "/login",
                  "/clear x", "/cost x", "/context x", "/compact\nfoo", "/clearx", "/CLEAR", "/Compact", "\t/clear", "/compact\x0b"):
            self.assertIsNotNone(self.V(t), repr(t))

    def test_length_boundary(self):
        self.assertIsNone(self.V("/compact " + "x" * (200 - 9)))
        self.assertIsNotNone(self.V("/compact " + "x" * (201 - 9)))

    def test_splitlines_gate(self):
        for sep in ("\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\r\n"):
            self.assertGreater(len(("a" + sep + "b").strip().splitlines()), 1, repr(sep))


# ---------------------------------------------------------------- cmd_send flow
class TestCmdSend(Base):
    def setUp(self):
        super().setUp()
        self.proj = Path("/p/alpha")
        self.patch(cm, "resolve_target", lambda a: self.proj)
        self.patch(cm, "find_running", lambda p: 7)
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%1", "0:alpha"))
        self.patch(cm, "self_project", lambda: None)
        self.patch(cm.time, "sleep", lambda s: None)
        self.caps = []
        self.patch(cm, "capture_pane", lambda pane, history=0, ansi=True: self.caps.pop(0) if self.caps else None)

    def send(self, text="/clear"):
        return run_out(cm.cmd_send, ["alpha", *text.split(" ")] if text else ["alpha"])

    def test_idle_sends_and_enters(self):
        self.caps = [(False, screen("")), (False, screen("/clear"))]
        out, err, code = self.send("/clear")
        self.assertIsNone(code, err)
        self.assertEqual(self.tmux.sent(), [("send-keys", "-t", "%1", "-l", "--", "/clear"), ("send-keys", "-t", "%1", "Enter")])
        self.assertIn("alpha: sent (6 chars)", out)

    def test_refuses_non_idle_without_sending(self):
        busy = screen("", extra="\nesc to interrupt")
        blocked = screen("", extra="\n│ Do you want to proceed?")
        for cap, want in [((False, busy), "busy"), ((False, screen("typed")), "draft"), ((False, blocked), "blocked"),
                          ((False, "just text"), "unknown"), ((True, screen("")), "copy-mode")]:
            self.tmux.calls.clear()
            self.caps = [cap]
            out, err, code = self.send("/clear")
            self.assertEqual(code, 1)
            self.assertIn(f"refusing to send: {want}", err)
            self.assertEqual(self.tmux.sent(), [])

    def test_refuses_agent_row_session(self):
        fx = (FIXTURES / "busy-main-with-agent-row.ansi.txt").read_text()
        self.caps = [(False, fx)]
        out, err, code = self.send("/clear")
        self.assertEqual(code, 1)
        self.assertEqual(self.tmux.sent(), [])

    def test_capture_failure_refuses(self):
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertEqual(self.tmux.sent(), [])

    def test_gate_mismatch_clears_and_never_enters(self):
        self.caps = [(False, screen("")), (False, screen("/cleaxr")), (False, screen("/cleaxr"))]
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertIn("draft left in box: /cleaxr", err)
        keys = [c[-1] for c in self.tmux.sent()]
        self.assertIn("C-u", keys)
        self.assertNotIn("Enter", keys)

    def test_gate_cleared(self):
        self.caps = [(False, screen("")), (False, screen("zzz")), (False, screen(""))]
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertIn("cleared, not sent", err)
        self.assertNotIn("Enter", [c[-1] for c in self.tmux.sent()])

    def test_submitted_box_empty_is_sent(self):
        self.caps = [(False, screen("")), (False, screen("/clear")), (False, screen(""))]
        out, err, code = self.send("/clear")
        self.assertIsNone(code, err)
        self.assertIn("sent", out)

    def test_turn_started_is_sent(self):
        self.caps = [(False, screen("")), (False, screen("/compact")), (False, screen("", extra="\nesc to interrupt"))]
        out, err, code = self.send("/compact")
        self.assertIsNone(code, err)
        self.assertIn("sent", out)

    def test_box_not_empty_after_enter_is_cleared_and_reported(self):
        self.caps = [(False, screen("")), (False, screen("/clear")), (False, screen("/clear"))]
        out, err, code = self.send("/clear")
        self.assertEqual(code, 1)
        self.assertIn("typed but not submitted (box not empty); cleared", err)
        self.assertNotIn("sent", out)
        self.assertEqual([c[-1] for c in self.tmux.sent()][-1], "C-u")

    def test_cost_panel_is_closed_with_escape_and_shown(self):
        panel = (FIXTURES / "real-cost-panel.ansi.txt").read_text()  # real /cost modal: no input box until Esc
        self.caps = [(False, screen("")), (False, screen("/cost")), (False, panel), (False, screen(""))]
        out, err, code = self.send("/cost")
        self.assertIsNone(code, err)
        self.assertEqual([c[-1] for c in self.tmux.sent()], ["/cost", "Enter", "Escape"])
        self.assertIn("alpha: sent (5 chars)", out)
        self.assertIn("Estimated cost:", out)

    def test_cost_panel_that_will_not_close_is_reported(self):
        panel = (FIXTURES / "real-cost-panel.ansi.txt").read_text()
        self.caps = [(False, screen("")), (False, screen("/cost")), (False, panel), (False, panel)]
        out, err, code = self.send("/cost")
        self.assertEqual(code, 1)
        self.assertIn("did not close", err)

    def test_escape_not_sent_for_dialog_when_transcript_mentions_esc_to_close(self):
        dlg = (FIXTURES / "real-permission-dialog.ansi.txt").read_text()
        dlg = "talking about the panel: esc to close\n" + dlg  # prose far above the live area
        self.assertEqual(cm.classify_text(dlg), "blocked")
        self.caps = [(False, screen("")), (False, screen("/compact")), (False, dlg)]
        out, err, code = self.send("/compact")
        self.assertNotIn("Escape", [c[-1] for c in self.tmux.sent()])

    def test_waits_for_lock_up_to_two_seconds(self):
        seen = []
        self.patch(cm, "lifecycle_lock", lambda wait=None: seen.append(wait) or contextlib.nullcontext(False))
        self.send()
        self.assertEqual(seen, [2])

    def test_gate_requires_draft_state(self):
        self.caps = [(False, screen("")), (False, screen("/clear", extra="\nesc to interrupt")), (False, screen(""))]
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertNotIn("Enter", [c[-1] for c in self.tmux.sent()])

    def test_gate_copy_mode_after_typing(self):
        self.caps = [(False, screen("")), (True, screen("/clear")), (False, screen(""))]
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertNotIn("Enter", [c[-1] for c in self.tmux.sent()])

    def test_lock_contended_dies_after_short_wait(self):
        self.patch(cm.time, "sleep", ORIG_SLEEP)
        with open(cm.CHANNELS_DIR / "lifecycle.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            t0 = time.monotonic()
            out, err, code = self.send()
            self.assertGreaterEqual(time.monotonic() - t0, 1.5)  # waits (wait=2) for a briefly-held lock, then gives up
        self.assertEqual(code, 1)
        self.assertIn("lifecycle busy", err)
        self.assertEqual(self.tmux.calls, [])

    def test_self_project_refused(self):
        self.patch(cm, "self_project", lambda: self.proj)
        self.caps = [(False, screen(""))]
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertEqual(self.tmux.sent(), [])

    def test_not_running(self):
        self.patch(cm, "find_running", lambda p: None)
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertIn("not running", err)
        self.assertEqual(self.tmux.sent(), [])

    def test_no_pane(self):
        self.patch(cm, "session_pane", lambda pid, panes=None: None)
        out, err, code = self.send()
        self.assertEqual(code, 1)
        self.assertIn("outside tmux", err)

    def test_trailing_semicolon_gets_space(self):
        self.caps = [(False, screen("")), (False, screen("/compact a;"))]
        self.send("/compact a;")
        self.assertEqual(self.tmux.sent()[0], ("send-keys", "-t", "%1", "-l", "--", "/compact a; "))

    def test_validation_before_any_tmux(self):
        for t in ("hello", "/exit", "!ls", "#x", "@x", "?x", "&x"):
            self.tmux.calls.clear()
            out, err, code = self.send(t)
            self.assertEqual(code, 1, t)
            self.assertEqual(self.tmux.calls, [], t)
        self.assertEqual(run_out(cm.cmd_send, ["alpha", " /clear"])[2], 1)
        self.assertEqual(run_out(cm.cmd_send, ["alpha", "/clear\x1b[A"])[2], 1)
        self.assertEqual(run_out(cm.cmd_send, ["alpha"])[2], 1)
        self.assertEqual(self.tmux.calls, [])


# ---------------------------------------------------------------- classify, box_input, pane_tail
class TestClassify(Base):
    C = staticmethod(cm.classify_text)

    def test_table(self):
        C = self.C
        self.assertEqual(C("Yes, I trust this folder"), "blocked")
        self.assertEqual(C(screen("")), "idle")
        self.assertEqual(C(screen(dim("continue with the next batch"))), "idle")
        self.assertEqual(C(screen("real draft text")), "draft")
        self.assertEqual(C(screen(dim("sugg") + "typed")), "draft")
        self.assertEqual(C(screen("", extra="\nesc to interrupt")), "busy")
        self.assertEqual(C(screen("", below="  ◯ general-purpose Running … 2m 45s")), "busy")
        self.assertEqual(C(screen("") + "  esc to interrupt"), "busy")
        self.assertEqual(C("Do you want to proceed?\n❯ 1. Yes\n  2. No"), "blocked")
        self.assertEqual(C(screen("", extra="\n│ Do you want to proceed?")), "blocked")
        self.assertEqual(C(screen("", extra=" Do you want me to continue?")), "idle")
        self.assertEqual(C(screen("") + "Enter to confirm · Esc to cancel"), "blocked")
        self.assertEqual(C(screen("", mid="❯ 2. foo\n")), "blocked")
        self.assertEqual(C("just some text"), "unknown")
        self.assertEqual(C(f"{R}\n❯ \n"), "unknown")
        self.assertEqual(C(f"{R}\nno prompt here\n{R}\n"), "unknown")
        self.assertEqual(C(f"{R}\n\u276f first\nsecond\n{R}\n"), "draft")

    def test_slash_menu_is_draft(self):
        menu = screen("/cl", below="  /clear   Clear conversation history\n  /compact  Compact the conversation")
        self.assertEqual(self.C(menu), "draft")

    # --- background agent rows (real capture: tests/fixtures/busy-main-with-agent-row.ansi.txt)
    def fixture(self):
        return (FIXTURES / "busy-main-with-agent-row.ansi.txt").read_text()

    def test_real_fixture_busy(self):
        self.assertEqual(self.C(self.fixture()), "busy")

    def test_agent_row_alone_is_busy(self):
        # main turn ended: no spinner, no "esc to interrupt", no "to manage" hint; only the agent row remains
        lines = [l for l in self.fixture().split("\n") if "Propagating" not in l]
        txt = "\n".join(lines).replace(" · esc to interrupt", "").replace(" · ↓ to manage", "")
        self.assertNotIn("esc to interrupt", txt)
        self.assertNotIn("to manage", txt)
        self.assertEqual(self.C(txt), "busy")

    def test_agent_stats_line_alone_is_busy(self):
        txt = screen("", below="  something  Patching… 6m 11s · ↓ 131.4k tokens")
        self.assertEqual(self.C(txt), "busy")
        self.assertEqual(self.C(screen("", below="  12s · ↑ 3 tokens")), "busy")

    def test_task_row_glyphs_and_manage_hint(self):
        for g in "◯○◌◉⏺●":
            self.assertEqual(self.C(screen("", below=f"  {g} reviewer  working")), "busy", g)
        self.assertEqual(self.C(screen("", below="  ⏵⏵ auto mode on · ↓ to manage")), "busy")

    def test_main_header_row_alone_is_idle(self):
        self.assertEqual(self.C(screen("", below="  \x1b[1m● main\x1b[0m")), "idle")
        self.assertEqual(self.C(screen("", below="  ◗ main")), "idle")

    def test_plain_idle_fixtures_stay_idle(self):
        footer = "  [user@ ] (main) ▶\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
        self.assertEqual(self.C(screen("", below=footer)), "idle")
        self.assertEqual(self.C(screen("", below="  ? for shortcuts")), "idle")
        txt = self.fixture().split("\n")
        i = next(k for k, l in enumerate(txt) if "Propagating" in l)
        top = "\n".join(txt[:i])  # transcript above the box
        idle = top + "\n" + "\n".join(l for l in txt[i + 1:] if "◯" not in l and "main" not in l.replace("(main)", "")
                                      and "esc to interrupt" not in l)
        self.assertEqual(self.C(idle.replace("auto mode on", "auto mode on")), "idle")

    def test_classify_pane_states(self):
        self.tmux.handlers.update({"display-message": CP("1\n"), "capture-pane": CP(screen(""))})
        self.assertEqual(cm.classify("%1"), "busy")
        self.tmux.handlers["display-message"] = CP("0\n")
        self.assertEqual(cm.classify("%1"), "idle")
        self.tmux.handlers["capture-pane"] = CP("", 1)
        self.assertEqual(cm.classify("%1"), "busy")
        self.tmux.handlers["display-message"] = CP("", 1)
        self.assertEqual(cm.classify("%1"), "busy")


class TestBoxInput(unittest.TestCase):
    def test_box(self):
        self.assertEqual(cm.box_input(screen("")), "")
        self.assertEqual(cm.box_input(screen("/clear")), "/clear")
        self.assertEqual(cm.box_input(screen("  /compact   a   b ")), "/compact a b")
        self.assertEqual(cm.box_input(screen(dim("suggestion") + "/clear")), "/clear")
        self.assertIsNone(cm.box_input("no box here"))
        self.assertIsNone(cm.box_input(f"{R}\n❯ x\n"))

    def test_wrapped(self):
        txt = f"{R}\n\u276f /compact aaaa bbbb\ncccc dddd\n{R}\n"
        self.assertEqual(cm.box_input(txt), "/compact aaaa bbbb cccc dddd")

    def test_slash_menu_below_box(self):
        m = screen("/clear", below="  /clear  Clear\n  /compact  Compact")
        self.assertEqual(cm.box_input(m), "/clear")

    def test_real_fixture(self):
        self.assertEqual(cm.box_input((FIXTURES / "busy-main-with-agent-row.ansi.txt").read_text()), "")


class TestPaneTail(unittest.TestCase):
    def test_cases(self):
        T = cm.pane_tail
        self.assertEqual(T("a\n\n\nb\nc\n", 2), ["b", "c"])
        self.assertEqual(T("a\n\n", 40), ["a"])
        self.assertEqual(T(f"{E}[31mred{E}[0m\n{E}]0;title\x07x\n", 5), ["red", "x"])
        self.assertEqual(T("a\r\nb\r\n", 5), ["a", "b"])
        self.assertEqual(T("héllo ✻ 日本\n", 5), ["héllo ✻ 日本"])
        self.assertEqual(T("", 5), ["(no output)"])
        self.assertEqual(T("  \n\n", 5), ["(no output)"])
        self.assertEqual(T("a\x07b\x00c\n", 5), ["abc"])
        self.assertEqual(T("\n".join(str(i) for i in range(500)), 200)[0], "300")


# ---------------------------------------------------------------- registry / pause / up / stop
class TestRegistry(Base):
    def test_register_merge(self):
        cm.register("/a/foo", "0", ["--model", "x"])
        added = cm.load_registry()["/a/foo"]["added"]
        cm.update_registry("/a/foo", paused=True, attention="crash loop")
        cm.register("/a/foo", "1", [])
        e = cm.load_registry()["/a/foo"]
        self.assertEqual((e["added"], e["tmux_session"], e["args"], e["paused"], e["attention"]),
                         (added, "1", [], True, "crash loop"))
        cm.register("/a/foo", "1", [], clear=("attention",))
        e = cm.load_registry()["/a/foo"]
        self.assertTrue(e["paused"])
        self.assertNotIn("attention", e)

    def test_file_modes(self):
        cm.register("/a/foo", "0", [])
        self.assertEqual(cm.REGISTRY_FILE.stat().st_mode & 0o777, 0o600)
        self.assertTrue(cm.REGISTRY_FILE.read_text().endswith("\n"))
        self.assertFalse([f for f in os.listdir(self.chan) if f.startswith("registry.json.")])

    def test_update_registry(self):
        self.assertFalse(cm.update_registry("/nope", paused=True))
        self.assertFalse(cm.REGISTRY_FILE.exists())
        cm.register("/a/x", "0", [])
        self.assertTrue(cm.update_registry("/a/x", paused=True, foo="bar"))
        self.assertTrue(cm.update_registry("/a/x", paused=None))
        e = cm.load_registry()["/a/x"]
        self.assertEqual(e["foo"], "bar")
        self.assertNotIn("paused", e)

    def test_update_registry_uses_lock(self):
        cm.register("/a/x", "0", [])
        with open(self.chan / "registry.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            done = []
            t = threading.Thread(target=lambda: (cm.update_registry("/a/x", paused=True), done.append(1)), daemon=True)
            t.start()
            time.sleep(0.3)
            self.assertFalse(done)  # blocked on the registry flock
            fcntl.flock(f, fcntl.LOCK_UN)
        t.join(3)
        self.assertTrue(done)

    def test_unregister_and_resolve(self):
        cm.register("/b/foo", "0", [])
        cm.register("/c/foo", "0", [])
        cm.register("/b/bar", "0", [])
        cm.ROOMS_FILE.write_text(json.dumps({"/d/baz": {"room_id": "!x"}}))
        self.assertEqual(cm.resolve_target("bar"), Path("/b/bar"))
        self.assertEqual(cm.resolve_target("baz"), Path("/d/baz"))
        for bad in ("foo", "nope"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.resolve_target(bad)
        self.assertTrue(cm.unregister("/b/bar"))
        self.assertFalse(cm.unregister("/b/bar"))

    def test_sanitize_adopt(self):
        S = cm.sanitize_args
        self.assertEqual(S(["--model", "x", "--continue", "-c", "--new-room", "--list", "--resume", "abc", "-r", "--room", "!r:s", "--", "prompt"]),
                         ["--model", "x", "--room", "!r:s"])
        self.assertEqual(S(["--resume", "--model", "x"]), ["--model", "x"])
        self.assertEqual(S(["--resume=foo", "--verbose"]), ["--verbose"])
        self.mkproc(500, 100, b"claude\0--plugin-dir\0/p\0--dangerously-load-development-channels\0plugin:matrix@inline\0--model\0opus\0--continue\0--\0hi\0")
        self.assertEqual(cm.adopted_args(500), ["--model", "opus"])
        self.assertEqual(cm.adopted_args(99999), [])


class TestPauseResume(Base):
    def setUp(self):
        super().setUp()
        self.proj = Path("/p/alpha")
        self.patch(cm, "resolve_target", lambda a: self.proj)
        self.patch(cm, "find_running", lambda p: None)

    def test_pause_registered(self):
        cm.register(self.proj, "0", ["--x"])
        out, _, code = run_out(cm.cmd_pause, ["alpha"])
        self.assertIsNone(code)
        self.assertTrue(cm.load_registry()[str(self.proj)]["paused"])
        self.assertEqual(cm.load_registry()[str(self.proj)]["args"], ["--x"])

    def test_pause_adopts_running(self):
        self.patch(cm, "find_running", lambda p: 9)
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%1", "3:alpha"))
        self.patch(cm, "adopted_args", lambda pid: ["--model", "opus"])
        run_out(cm.cmd_pause, ["alpha"])
        e = cm.load_registry()[str(self.proj)]
        self.assertEqual((e["tmux_session"], e["args"], e["paused"]), ("3", ["--model", "opus"], True))

    def test_pause_unknown_dies(self):
        _, err, code = run_out(cm.cmd_pause, ["alpha"])
        self.assertEqual(code, 1)
        self.assertEqual(cm.load_registry(), {})

    def test_resume_clears_both(self):
        cm.register(self.proj, "0", [])
        cm.update_registry(self.proj, paused=True, attention="x")
        out, _, code = run_out(cm.cmd_resume, ["alpha"])
        self.assertIsNone(code)
        e = cm.load_registry()[str(self.proj)]
        self.assertNotIn("paused", e)
        self.assertNotIn("attention", e)

    def test_resume_unregistered_dies(self):
        self.assertEqual(run_out(cm.cmd_resume, ["alpha"])[2], 1)

    def test_usage(self):
        self.assertEqual(run_out(cm.cmd_pause, [])[2], 1)
        self.assertEqual(run_out(cm.cmd_resume, ["-x"])[2], 1)


class TestUp(Base):
    def setUp(self):
        super().setUp()
        self.patch(cm, "find_all_running", lambda: {})
        self.patch(cm, "find_running", lambda p: None)
        self.depths, self.spawned, self.lock_calls = [], [], []
        orig = cm.lifecycle_lock

        @contextlib.contextmanager
        def counting(wait=None):
            self.lock_calls.append(wait)
            with orig(wait) as got:
                yield got
        self.patch(cm, "lifecycle_lock", counting)

        def fake_spawn(project, **kw):
            self.depths.append(cm._depth())
            self.spawned.append((project, kw))
            return "ready"
        self.patch(cm, "do_spawn", fake_spawn)

    def test_nothing_down_no_lock(self):
        cm.register("/p/a", "0", [])
        self.patch(cm, "find_all_running", lambda: {Path("/p/a"): 1})
        out, _, code = run_out(cm.cmd_up, [])
        self.assertTrue(out.startswith(cm.UP_NOTHING))
        self.assertEqual(self.lock_calls, [])

    def test_lock_held_across_loop(self):
        for n in ("a", "b", "c"):
            cm.register(f"/p/{n}", "0", ["--x"])
        out, _, code = run_out(cm.cmd_up, [])
        self.assertIsNone(code)
        self.assertEqual(self.depths, [1, 1, 1])
        self.assertEqual(len(self.lock_calls), 1)  # one lock around the loop, not one per spawn
        self.assertEqual(out.count("started (ready)"), 3)
        self.assertEqual(cm._depth(), 0)

    def test_skips_paused_and_attention_with_sentinel_suffix(self):
        for n in "abc":
            cm.register(f"/p/{n}", "0", [])
        cm.update_registry("/p/b", paused=True)
        cm.update_registry("/p/c", attention="crash loop")
        cm.update_registry("/p/a", paused=True)
        out, _, code = run_out(cm.cmd_up, [])
        self.assertTrue(out.startswith(cm.UP_NOTHING), out)
        self.assertIn("2 paused", out)
        self.assertIn("1 needs attention: c", out)
        self.assertEqual(self.spawned, [])

    def test_mixed_started_and_skipped(self):
        cm.register("/p/a", "0", [])
        cm.register("/p/b", "0", [])
        cm.update_registry("/p/b", paused=True)
        out, _, code = run_out(cm.cmd_up, [])
        self.assertIsNone(code)
        self.assertIn("a: started (ready)", out)
        self.assertIn("b: paused (skipped)", out)
        self.assertEqual([p for p, _ in self.spawned], [Path("/p/a")])

    def test_up_name_running(self):
        cm.register("/p/a", "0", [])
        self.patch(cm, "find_all_running", lambda: {Path("/p/a"): 4})
        self.patch(cm, "resolve_target", lambda a: Path("/p/a"))
        out, _, code = run_out(cm.cmd_up, ["a"])
        self.assertIsNone(code)
        self.assertIn("a: already running", out)
        self.assertEqual(self.spawned, [])

    def test_up_name_starts_paused_and_flagged(self):
        cm.register("/p/a", "0", [])
        cm.update_registry("/p/a", paused=True, attention="x")
        self.patch(cm, "resolve_target", lambda a: Path("/p/a"))
        out, _, code = run_out(cm.cmd_up, ["a"])
        self.assertIsNone(code)
        self.assertEqual(len(self.spawned), 1)
        self.assertTrue(cm.load_registry()["/p/a"]["paused"])  # stays paused

    def test_failure_rc1(self):
        cm.register("/p/a", "0", [])
        cm.register("/p/b", "0", [])

        def boom(project, **kw):
            if project.name == "a":
                cm.die("nope")
            return "ready"
        self.patch(cm, "do_spawn", boom)
        out, err, code = run_out(cm.cmd_up, [])
        self.assertEqual(code, 1)
        self.assertIn("a: failed", out)
        self.assertIn("b: started", out)

    def test_up_unregistered_name_dies(self):
        self.patch(cm, "resolve_target", lambda a: Path("/p/zz"))
        self.assertEqual(run_out(cm.cmd_up, ["zz"])[2], 1)

    def test_usage(self):
        self.assertEqual(run_out(cm.cmd_up, ["a", "b"])[2], 1)
        self.assertEqual(run_out(cm.cmd_up, ["--x"])[2], 1)


class TestDoSpawnAttention(Base):
    def test_clears_attention_and_keeps_paused(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        cm.register(proj, "0", [])
        cm.update_registry(proj, attention="crash", paused=True)
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "find_running", lambda p: None)
        self.patch(cm, "pick_tmux_session", lambda s: "0")
        self.patch(cm, "cleanup_stale_windows", lambda p: None)
        self.patch(cm, "launch_window", lambda *a, **k: ("@1", "%1", "0:x"))
        self.patch(cm, "wait_ready", lambda *a: "ready")
        cm.do_spawn(proj, cont=True)
        e = cm.load_registry()[str(proj)]
        self.assertNotIn("attention", e)
        self.assertTrue(e["paused"])
        cm.update_registry(proj, attention="crash")
        cm.do_spawn(proj, cont=True, clear_attention=False)  # the PHASE B _recover path
        self.assertEqual(cm.load_registry()[str(proj)]["attention"], "crash")


class TestCmdStop(Base):
    def test_lock_held_even_without_pid_and_unregister_inside(self):
        proj = Path("/p/a")
        cm.register(proj, "0", [])
        depths = {}
        self.patch(cm, "resolve_target", lambda a: proj)

        def fr(p):
            depths["find"] = cm._depth()
        self.patch(cm, "find_running", fr)
        orig_unreg = cm.unregister

        def unreg(p):
            depths["unreg"] = cm._depth()
            return orig_unreg(p)
        self.patch(cm, "unregister", unreg)
        out, _, code = run_out(cm.cmd_stop, ["a"])
        self.assertIsNone(code)
        self.assertEqual(depths, {"find": 1, "unreg": 1})
        self.assertIn("not running, unregistered", out)
        self.assertEqual(cm._depth(), 0)

    def test_with_pid_graceful(self):
        proj = Path("/p/a")
        cm.register(proj, "0", [])
        self.patch(cm, "resolve_target", lambda a: proj)
        self.patch(cm, "find_running", lambda p: 5)
        seen = []
        self.patch(cm, "graceful_exit", lambda pid: seen.append(cm._depth()) or "ok")
        out, _, code = run_out(cm.cmd_stop, ["a"])
        self.assertEqual(seen, [1])
        self.assertIn("stopped, unregistered", out)

    def test_failure_leaves_registered(self):
        proj = Path("/p/a")
        cm.register(proj, "0", [])
        self.patch(cm, "resolve_target", lambda a: proj)
        self.patch(cm, "find_running", lambda p: 5)
        for res in ("uncertain", "busy"):
            self.patch(cm, "graceful_exit", lambda pid, r=res: r)
            self.assertEqual(run_out(cm.cmd_stop, ["a"])[2], 1)
            self.assertIn(str(proj), cm.load_registry())
        self.assertEqual(cm._depth(), 0)


# ---------------------------------------------------------------- status
class TestStatus(Base):
    def test_fmt_duration(self):
        F = cm.fmt_duration
        self.assertEqual([F(0), F(59), F(60), F(125), F(3599), F(3600), F(3725), F(86399), F(90000)],
                         ["0s", "59s", "1m00s", "2m05s", "59m59s", "1h00m", "1h02m", "23h59m", "1d1h"])
        self.assertEqual(F(-5), "0s")

    def test_proc_uptime(self):
        (cm.PROC / "uptime").write_text("1000.50 2000.00\n")
        self.mkproc(10, 1)
        hz = os.sysconf("SC_CLK_TCK")
        fields = ["S", "1"] + ["0"] * 17 + [str(int(400 * hz))]  # field 22 = starttime
        (cm.PROC / "10" / "stat").write_text("10 (a b) " + " ".join(fields) + " 0 0")
        self.assertAlmostEqual(cm.proc_uptime(10), 600.5, places=1)
        self.assertIsNone(cm.proc_uptime(99999))

    def test_model_text(self):
        self.patch(cm, "adopted_args", lambda pid: ["--model", "opus"])
        self.assertEqual(cm.model_text(5, {"args": ["--model", "opus"]}), "opus")
        self.assertEqual(cm.model_text(5, {"args": []}), "opus→default")
        self.assertEqual(cm.model_text(5, {"args": ["--model", "haiku"]}), "opus→haiku")
        self.assertEqual(cm.model_text(5, None), "opus")
        self.patch(cm, "adopted_args", lambda pid: [])
        self.assertEqual(cm.model_text(5, {"args": []}), "default")
        self.assertEqual(cm.model_text(5, {"args": ["--model", "sonnet"]}), "default→sonnet")
        self.assertEqual(cm.model_text(None, {"args": ["--model", "sonnet"]}), "sonnet")
        self.assertEqual(cm.model_text(None, {"args": []}), "default")

    def test_turn_text(self):
        T = cm.turn_text
        w = {"updated": 1000, "busy_since": {"/p/a": 940}}
        self.assertEqual(T("busy", "/p/a", w, 1010), "1m10s")
        self.assertEqual(T("idle", "/p/a", w, 1010), "-")
        self.assertEqual(T("busy", "/p/a", None, 1010), "?")
        self.assertEqual(T("busy", "/p/a", w, 1000 + cm.WATCH_STALE + 1), "?")
        self.assertEqual(T("busy", "/p/zz", w, 1010), "?")

    def run_status(self, running, states, watch=None):
        self.patch(cm, "find_all_running", lambda: running)
        self.patch(cm, "pane_map", lambda: {})
        self.patch(cm, "session_state", lambda pid, panes=None: states.get(pid, ("down", None, None)))
        self.patch(cm, "read_watch", lambda: watch)
        self.patch(cm, "proc_uptime", lambda pid: 3725.0)
        self.patch(cm, "adopted_args", lambda pid: ["--model", "opus"] if pid == 1 else [])
        return run_out(cm.cmd_status, [])[0].splitlines()

    def test_rows(self):
        cm.register("/p/a", "0", [])
        cm.register("/p/b", "0", ["--model", "haiku"])
        cm.register("/p/c", "0", [])
        cm.update_registry("/p/b", paused=True)
        cm.update_registry("/p/c", attention="crash loop")
        cm.ROOMS_FILE.write_text(json.dumps({"/p/a": {"room_id": "!r:s"}}))
        running = {Path("/p/a"): 1, Path("/p/z"): 2}
        states = {1: ("busy", "%1", "0:a"), 2: ("idle", "%2", "0:z")}
        now = time.time()
        lines = self.run_status(running, states, {"updated": now, "busy_since": {"/p/a": now - 125}})
        self.assertEqual(lines[0].split(), ["STATE", "PROJECT", "MODEL", "UP", "TURN", "TMUX", "ROOM"])
        rows = {next(t for t in l.split() if t.startswith("/p/")): l for l in lines[1:] if " /p/" in l}
        a = rows["/p/a"].split()
        self.assertEqual(a[:2], ["busy", "/p/a"])
        self.assertEqual(a[2:7], ["opus→default", "1h02m", "2m05s", "0:a", "!r:s"])
        self.assertIn("[paused]", rows["/p/b"])
        self.assertIn("haiku", rows["/p/b"])
        self.assertIn("[attn]", rows["/p/c"])
        self.assertTrue(rows["/p/z"].startswith("*idle"))
        self.assertTrue(any(l.startswith("* running but not registered") for l in lines))
        col = lines[0].index("PROJECT")  # alignment: PROJECT column starts at the same offset on every row
        for l in lines[:5]:
            self.assertIn(l[col:col + 2], ("PR", "/p"), l)

    def test_turn_unknown_and_scope_footer(self):
        cm.register("/p/a", "0", [])
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest"}):
            lines = self.run_status({Path("/p/a"): 1}, {1: ("busy", "%1", "cmtest:a")}, None)
        self.assertEqual(lines[1].split()[4], "?")
        self.assertEqual(lines[-1], "scope: cmtest")

    def test_no_sessions(self):
        self.assertEqual(self.run_status({}, {}), ["no sessions"])
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest"}):
            self.assertEqual(self.run_status({}, {}), ["no sessions", "scope: cmtest"])

    def test_read_watch(self):
        self.assertIsNone(cm.read_watch())
        (self.chan / "watch.json").write_text("{bad")
        self.assertIsNone(cm.read_watch())
        (self.chan / "watch.json").write_text('{"updated": 1}')
        self.assertEqual(cm.read_watch(), {"updated": 1})


# ---------------------------------------------------------------- restart_session / restart_many / model / clear
class TestRestart(Base):
    def setUp(self):
        super().setUp()
        self.patch(cm, "find_all_running", lambda: {})
        self.patch(cm, "pane_map", lambda: {})
        self.patch(cm, "self_project", lambda: None)
        self.rs, self.result = [], {}

        def fake_rs(project, sess, args, wait=False, cont=True):
            self.rs.append((project.name, sess, list(args), wait, cont))
            return self.result.get(project.name, "restarted (ready)")
        self.patch(cm, "restart_session", fake_rs)

    def test_restart_session_semantics(self):
        spawned = []
        self.patch(cm, "restart_session", ORIG_RESTART_SESSION)
        self.patch(cm, "find_running", lambda p: 111)
        self.patch(cm, "session_state", lambda pid, panes=None: ("idle", "%9", "0:w"))
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%9", "0:w"))
        self.patch(cm, "do_spawn", lambda proj, **k: spawned.append(k) or "ready")
        self.patch(cm, "graceful_exit", lambda pid: "uncertain")
        r = cm.restart_session(Path("/a"), "0", [], False)
        self.assertTrue(r.startswith("uncertain (check window %9)") and not spawned)
        self.patch(cm, "graceful_exit", lambda pid: "draft")
        self.assertTrue(cm.restart_session(Path("/a"), "0", []).startswith("skipped: draft") and not spawned)
        self.patch(cm, "graceful_exit", lambda pid: "ok")
        self.assertEqual(cm.restart_session(Path("/a"), "0", ["--m"]), "restarted (ready)")
        self.assertTrue(spawned[0]["cont"])
        self.assertEqual(spawned[0]["extra"], ["--m"])
        self.assertEqual(cm.restart_session(Path("/a"), "0", [], cont=False), "restarted (ready)")
        self.assertFalse(spawned[1]["cont"])
        self.patch(cm, "do_spawn", lambda proj, **k: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertTrue(cm.restart_session(Path("/a"), "0", []).startswith("failed"))

    def test_model_single_saves_before_restart(self):
        proj = Path("/p/a")
        cm.register(proj, "0", ["--x", "--model", "haiku"])
        self.patch(cm, "resolve_target", lambda a: proj)
        seen = []
        self.patch(cm, "restart_session",
                   lambda *a, **k: seen.append(cm.load_registry()[str(proj)]["args"]) or "restarted (ready)")
        out, _, code = run_out(cm.cmd_model, ["a", "opus"])
        self.assertIsNone(code)
        self.assertEqual(seen, [["--x", "--model", "opus"]])
        self.assertIn("a: restarted (ready)", out)

    def test_model_busy_note(self):
        proj = Path("/p/a")
        cm.register(proj, "0", [])
        self.patch(cm, "resolve_target", lambda a: proj)
        self.result["a"] = "skipped: busy"
        out, _, _ = run_out(cm.cmd_model, ["a", "sonnet"])
        self.assertIn("skipped: busy; model sonnet saved, applies at next restart", out)
        self.assertEqual(cm.load_registry()[str(proj)]["args"], ["--model", "sonnet"])

    def test_model_default_strips(self):
        proj = Path("/p/a")
        cm.register(proj, "0", ["--model", "opus"])
        self.patch(cm, "resolve_target", lambda a: proj)
        run_out(cm.cmd_model, ["a", "default"])
        self.assertEqual(cm.load_registry()[str(proj)]["args"], [])

    def test_model_rejects_invalid_without_touching_registry(self):
        proj = Path("/p/a")
        cm.register(proj, "0", ["--model", "opus"])
        self.patch(cm, "resolve_target", lambda a: proj)
        for bad in ("opus --x", "a;b", "claude-x$(id)", "Opus"):
            self.assertEqual(run_out(cm.cmd_model, ["a", bad])[2], 1)
        self.assertEqual(run_out(cm.cmd_model, ["a"])[2], 1)
        self.assertEqual(self.rs, [])
        self.assertEqual(cm.load_registry()[str(proj)]["args"], ["--model", "opus"])

    def test_model_unknown_project_state_dies(self):
        self.patch(cm, "resolve_target", lambda a: Path("/p/nobody"))
        self.assertEqual(run_out(cm.cmd_model, ["nobody", "opus"])[2], 1)
        self.assertEqual(self.rs, [])

    def test_model_all_skips_paused_entirely(self):
        cm.register("/p/a", "0", [])
        cm.register("/p/b", "0", ["--model", "haiku"])
        cm.update_registry("/p/b", paused=True)
        out, _, _ = run_out(cm.cmd_model, ["--all", "opus"])
        self.assertIn("b: paused (skipped)", out)
        self.assertEqual([r[0] for r in self.rs], ["a"])
        self.assertEqual(cm.load_registry()["/p/b"]["args"], ["--model", "haiku"])  # not saved
        self.assertEqual(cm.load_registry()["/p/a"]["args"], ["--model", "opus"])

    def test_targeted_acts_on_paused_and_stays_paused(self):
        proj = Path("/p/b")
        cm.register(proj, "0", [])
        cm.update_registry(proj, paused=True)
        self.patch(cm, "resolve_target", lambda a: proj)
        run_out(cm.cmd_restart, ["b", "--model", "opus"])
        self.assertEqual([r[0] for r in self.rs], ["b"])
        e = cm.load_registry()[str(proj)]
        self.assertEqual(e["args"], ["--model", "opus"])
        self.assertTrue(e["paused"])

    def test_restart_all_paused_and_model(self):
        cm.register("/p/a", "0", [])
        cm.register("/p/b", "0", [])
        cm.update_registry("/p/b", paused=True)
        out, _, _ = run_out(cm.cmd_restart_all, ["--model", "opus"])
        self.assertIn("b: paused (skipped)", out)
        self.assertEqual([r[0] for r in self.rs], ["a"])

    def test_restart_all_no_sessions(self):
        self.assertIn("restart-all: no sessions", run_out(cm.cmd_restart_all, [])[0])

    def test_adopt_running_with_model(self):
        proj = Path("/p/a")
        self.patch(cm, "find_all_running", lambda: {proj: 4})
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%1", "7:a"))
        self.patch(cm, "adopted_args", lambda pid: ["--x"])
        run_out(cm.restart_many, [proj], False, None, "opus")
        e = cm.load_registry()[str(proj)]
        self.assertEqual((e["tmux_session"], e["args"]), ("7", ["--x", "--model", "opus"]))

    def test_self_restart_passes_final_args(self):
        me = Path("/p/me")
        cm.register(me, "0", ["--x"])
        self.patch(cm, "self_project", lambda: me)
        popen = []
        self.patch(cm.subprocess, "Popen", lambda cmd, **k: popen.append(cmd))
        run_out(cm.restart_many, [me], False, None, "opus")
        self.assertEqual(self.rs, [])
        self.assertEqual(popen[0][2:], [str(me), "--", "--x", "--model", "opus"])
        popen.clear()
        run_out(cm.restart_many, [me], False, None, None, False, True)  # clear
        self.assertEqual(popen[0][2:], [str(me), "--fresh"])
        popen.clear()
        run_out(cm.restart_many, [me], False, None)  # plain restart: registry read at restart time
        self.assertEqual(popen[0][2:], [str(me)])

    def test_self_paused_skipped_in_bulk(self):
        me = Path("/p/me")
        cm.register(me, "0", [])
        cm.update_registry(me, paused=True)
        self.patch(cm, "self_project", lambda: me)
        popen = []
        self.patch(cm.subprocess, "Popen", lambda cmd, **k: popen.append(cmd))
        run_out(cm.restart_many, [me], False, None, None, True)
        self.assertEqual(popen, [])

    def test_clear_uses_fresh(self):
        proj = Path("/p/a")
        cm.register(proj, "0", ["--model", "opus"])
        self.patch(cm, "resolve_target", lambda a: proj)
        out, _, code = run_out(cm.cmd_clear, ["a", "--wait"])
        self.assertIsNone(code)
        self.assertEqual(self.rs, [("a", "0", ["--model", "opus"], True, False)])
        self.assertEqual(run_out(cm.cmd_clear, ["a", "--", "x"])[2], 1)

    def test_restart_self_fresh_arg_parsing(self):
        calls = []
        self.patch(cm, "restart_session",
                   lambda p, s, a, wait=False, cont=True: calls.append((a, cont)) or "restarted (ready)")
        self.patch(cm, "find_running", lambda p: None)
        for argv, want in [(["/p/a"], ([], True)), (["/p/a", "--fresh"], ([], False)),
                           (["/p/a", "--", "--x"], (["--x"], True)), (["/p/a", "--fresh", "--", "--x"], (["--x"], False))]:
            cm.register("/p/a", "0", [])
            calls.clear()
            so, se = sys.stdout, sys.stderr
            try:
                cm.cmd_restart_self(argv)
            finally:
                sys.stdout, sys.stderr = so, se
            self.assertEqual(calls, [want], argv)


# ---------------------------------------------------------------- settings, control room, locks
class TestSettings(Base):
    def setUp(self):
        super().setUp()
        cm._settings_logged.clear()

    def write(self, s):
        (self.chan / "daemon-settings.json").write_text(s)

    def test_defaults(self):
        s = cm.load_settings(None)
        self.assertFalse(s["auto_recover"])
        self.assertEqual(s["busy_alert_minutes"], 45.0)

    def test_values(self):
        self.write('{"auto_recover": true, "busy_alert_minutes": 0.2}')
        self.assertEqual(cm.load_settings(None), {"auto_recover": True, "busy_alert_minutes": 0.2})
        self.write('{"auto_recover": "yes", "busy_alert_minutes": -3}')
        self.assertEqual(cm.load_settings(None), {"auto_recover": False, "busy_alert_minutes": 45.0})
        self.write('{"auto_recover": 1}')
        self.assertFalse(cm.load_settings(None)["auto_recover"])

    def test_keeps_last_good_and_logs_once(self):
        self.write('{"auto_recover": true}')
        good = cm.load_settings(None)
        self.write("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            a = cm.load_settings(good)
            b = cm.load_settings(good)
        off = dict(good, auto_recover=False)  # fails closed: kill switch off, other values from the last good read
        self.assertEqual((a, b), (off, off))
        self.assertEqual(err.getvalue().count("daemon-settings.json"), 1)
        self.write("[1]")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cm.load_settings(good), off)
        self.write('{"auto_recover": true}')  # a later good read re-enables
        self.assertTrue(cm.load_settings(off)["auto_recover"])

    def test_error_keeps_busy_alert_minutes_from_last_good(self):
        self.write('{"auto_recover": true, "busy_alert_minutes": 7}')
        good = cm.load_settings(None)
        self.write("{nope")
        with contextlib.redirect_stderr(io.StringIO()):
            got = cm.load_settings(good)
        self.assertEqual(got, {"auto_recover": False, "busy_alert_minutes": 7.0})

    def test_invalid_at_start_is_off(self):
        self.write("{bad")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(cm.load_settings(None)["auto_recover"])

    def test_unreadable_at_start_is_off(self):
        (self.chan / "daemon-settings.json").mkdir()  # reading a directory -> OSError
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(cm.load_settings(None)["auto_recover"])


class FakeMx:
    bot = "@bot:s"

    def __init__(self):
        self.created, self.joined = [], []

    def space(self, env):
        return None

    def join(self, r):
        self.joined.append(r)

    def create_room(self, *a):
        self.created.append(a)
        return "!new:s"

    def prepare_room(self, *a):
        pass

    def q(self, s):
        return s

    def call(self, *a, **k):
        return {}


class TestControlRoom(Base):
    def test_unparsable_dies_no_new_room(self):
        for bad in ("{oops", "[]", '{"room_id": ""}', '{"other": 1}', '{"room_id": 5}'):
            cm.CONTROL_FILE.write_text(bad)
            mx = FakeMx()
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.ensure_control_room(mx, {}, ["@u:s"])
            self.assertEqual(mx.created, [], bad)
            self.assertEqual(cm.CONTROL_FILE.read_text(), bad)

    def test_existing_joined(self):
        cm.CONTROL_FILE.write_text('{"room_id": "!old:s"}')
        mx = FakeMx()
        self.assertEqual(cm.ensure_control_room(mx, {}, ["@u:s"]), "!old:s")
        self.assertEqual((mx.created, mx.joined), ([], ["!old:s"]))

    def test_creates_when_missing(self):
        mx = FakeMx()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cm.ensure_control_room(mx, {}, ["@u:s"]), "!new:s")
        self.assertEqual(json.loads(cm.CONTROL_FILE.read_text()), {"room_id": "!new:s"})


class TestLocks(Base):
    def test_daemon_lock_single_instance(self):
        cm.daemon_lock()
        first = cm._daemon_lock_fd
        self.addCleanup(first.close)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cm.daemon_lock()
        self.assertIs(cm._daemon_lock_fd, first)

    def test_daemon_lock_per_state_dir(self):
        cm.daemon_lock()
        a = cm._daemon_lock_fd
        self.addCleanup(a.close)
        with mock.patch.object(cm, "CHANNELS_DIR", self.tmp / "other"):
            cm.daemon_lock()  # independent lock: no collision
            self.addCleanup(cm._daemon_lock_fd.close)
            self.assertIsNot(cm._daemon_lock_fd, a)

    def test_lifecycle_reentrant_and_exclusive(self):
        with cm.lifecycle_lock():
            with cm.lifecycle_lock():
                self.assertEqual(cm._depth(), 2)
            f = open(self.chan / "lifecycle.lock", "a")
            self.addCleanup(f.close)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(cm._depth(), 0)

    def test_lifecycle_nonblocking_and_bounded(self):
        with open(self.chan / "lifecycle.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with cm.lifecycle_lock(wait=0) as got:
                self.assertFalse(got)
                self.assertEqual(cm._depth(), 0)
            t0 = time.monotonic()
            with cm.lifecycle_lock(wait=0.3) as got:
                self.assertFalse(got)
            self.assertGreaterEqual(time.monotonic() - t0, 0.25)
        with cm.lifecycle_lock(wait=0) as got:
            self.assertTrue(got)
            self.assertEqual(cm._depth(), 1)
            with cm.lifecycle_lock(wait=0) as got2:  # re-entrant even non-blocking
                self.assertTrue(got2)
        self.assertEqual(cm._depth(), 0)

    def test_flock_announce_suppressed_for_short_waits(self):
        f = open(self.chan / "x.lock", "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        threading.Timer(0.4, lambda: (fcntl.flock(f, fcntl.LOCK_UN), f.close())).start()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with cm.flock("x.lock", "waiting..."):
                pass
        self.assertEqual(err.getvalue(), "")

    def test_flock_announces_after_quiet_period(self):
        self.patch(cm, "FLOCK_QUIET", 0.2)
        f = open(self.chan / "x.lock", "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        threading.Timer(0.8, lambda: (fcntl.flock(f, fcntl.LOCK_UN), f.close())).start()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with cm.flock("x.lock", "waiting..."):
                pass
        self.assertIn("waiting...", err.getvalue())

    def test_atomic_write(self):
        cm.save_rooms({"a": 1})
        self.assertFalse([f for f in os.listdir(self.chan) if f.startswith("rooms.json.")])
        self.assertEqual(cm.ROOMS_FILE.stat().st_mode & 0o777, 0o600)


# ---------------------------------------------------------------- queue / events
class TestQueue(Base):
    def test_expiry(self):
        ran, notes = [], []
        job = cm.make_job("!restart-all", lambda: ran.append(1), now=1000.0)
        self.assertFalse(cm.run_job(job, notes.append, now=1000.0 + cm.JOB_TTL + 1))
        self.assertEqual(ran, [])
        self.assertIn("!restart-all expired", notes[0])
        self.assertIn("resend it", notes[0])
        self.assertTrue(cm.run_job(job, notes.append, now=1000.0 + cm.JOB_TTL - 1))
        self.assertEqual(ran, [1])
        for d in ("!clear", "!model", "!stop", "!spawn"):
            notes.clear()
            self.assertFalse(cm.run_job(cm.make_job(d, lambda: ran.append(2), now=0), notes.append, now=500))
            self.assertIn(d, notes[0])

    def test_startup_exempt(self):
        ran = []
        job = cm.make_job("startup up", lambda: ran.append(1), ttl=None, now=0)
        self.assertTrue(cm.run_job(job, lambda t: self.fail(t), now=10 ** 6))
        self.assertEqual(ran, [1])

    def test_worker_posts_expiry(self):
        q = queue.Queue()
        notes, done = [], threading.Event()
        q.put(cm.make_job("!clear", lambda: None, now=time.monotonic() - 1000))
        q.put(cm.make_job("end", done.set, ttl=None))
        threading.Thread(target=cm.worker, args=(q, notes.append), daemon=True).start()
        self.assertTrue(done.wait(3))
        self.assertEqual(len(notes), 1)

    def test_run_self_timeouts(self):
        seen = []
        self.patch(cm.subprocess, "run", lambda *a, **k: seen.append(k["timeout"]) or CP("ok"))
        cm.run_self(["status"])
        cm.run_self(["restart", "a"])
        cm.run_self(["model", "a", "opus"])
        cm.run_self(["_recover", "/x"], timeout=300)
        self.assertEqual(seen, [120, None, None, 300])


class TestHandleEvent(Base):
    def setUp(self):
        super().setUp()
        self.mx = FakeMx()
        self.posted, self.handled = [], []
        self.patch(cm, "post", lambda mx, room, content: self.posted.append(content) or True)
        self.patch(cm, "handle_command", lambda mx, room, cmd, argv: self.handled.append((cmd, argv)))
        self.jobs = queue.Queue()

    def ev(self, body, sender="@u:s", msgtype="m.text"):
        return {"type": "m.room.message", "sender": sender, "content": {"msgtype": msgtype, "body": body}}

    def h(self, ev, bot_ok=False):
        return cm.handle_event(self.mx, "!r:s", ev, self.jobs, allowed={"@u:s"}, bot_ok=bot_ok)

    def test_allowlist(self):
        self.assertTrue(self.h(self.ev("!status")))
        self.assertFalse(self.h(self.ev("!status", sender="@evil:s")))
        self.assertEqual(self.handled, [("status", [])])

    def test_bot_ignored_unless_scope_ok(self):
        self.assertFalse(self.h(self.ev("!status", sender="@bot:s")))
        self.assertTrue(self.h(self.ev("!status", sender="@bot:s"), bot_ok=True))
        self.assertEqual(self.handled, [("status", [])])

    def test_notice_and_non_commands_ignored(self):
        self.assertFalse(self.h(self.ev("!status", msgtype="m.notice")))
        self.assertFalse(self.h(self.ev("hello")))
        self.assertEqual(self.handled, [])

    def test_lifecycle_queued_inline_not(self):
        self.h(self.ev("!restart-all"))
        self.h(self.ev("!clear a"))
        self.h(self.ev("!send a /clear"))
        self.h(self.ev("!tail a"))
        self.assertEqual(self.jobs.qsize(), 2)
        self.assertEqual([c for c, _ in self.handled], ["send", "tail"])  # inline, never via the queue

    def test_multiline_send_rejected(self):
        for sep in ("\n", "\r\n", "\x0b", "\x0c", "\x85", "\u2028"):
            self.posted.clear()
            self.h(self.ev("!send a /clear" + sep + "/exit"))
            self.assertIn("single line", self.posted[0]["body"])
        self.assertEqual(self.handled, [])
        self.assertEqual(self.jobs.qsize(), 0)
        self.h(self.ev("!send a /clear\n"))  # trailing newline alone is fine
        self.assertEqual(self.handled, [("send", ["a", "/clear"])])

    def test_sender_allowed(self):
        S = cm.sender_allowed
        self.assertTrue(S("@u:s", "@bot:s", {"@u:s"}, False))
        self.assertFalse(S("@x:s", "@bot:s", {"@u:s"}, True))
        self.assertFalse(S("@bot:s", "@bot:s", {"@u:s"}, False))
        self.assertFalse(S("@bot:s", "@bot:s", {"@bot:s"}, False))  # allowlist cannot grant the bot either
        self.assertTrue(S("@bot:s", "@bot:s", {"@u:s"}, True))
        self.assertFalse(S(None, "@bot:s", set(), False))

    def test_handle_command_posts(self):
        self.patch(cm, "handle_command", ORIG_HANDLE_COMMAND)
        self.patch(cm, "run_self", lambda argv, **k: (True, "out"))
        cm.handle_command(self.mx, "!r", "model", ["a", "opus"])
        self.assertEqual(self.posted[0]["body"], "⏳ running model…")
        self.assertEqual(self.posted[1]["body"], "out")
        self.posted.clear()
        cm.handle_command(self.mx, "!r", "model", ["a", "Opus"])
        self.assertTrue(self.posted[0]["body"].startswith("⚠️ command failed"))
        self.posted.clear()
        cm.handle_command(self.mx, "!r", "help", [])
        self.assertIn("!model", self.posted[0]["body"])


class TestNotice(unittest.TestCase):
    def test_format(self):
        c = cm.format_notice("<b>&x</b>", False)
        self.assertEqual(c["formatted_body"], "⚠️ command failed<pre><code>&lt;b&gt;&amp;x&lt;/b&gt;</code></pre>")
        ok = cm.format_notice("hi", True)
        self.assertEqual(ok["body"], "hi")
        self.assertNotIn("⚠️", ok["formatted_body"])
        self.assertLess(len(cm.format_notice("a" * 9000, True)["body"]), 3600)
        self.assertEqual(cm.format_notice("  ", True)["body"], "(no output)")

    def test_post_returns_bool(self):
        class M:
            def __init__(self, r):
                self.r = r

            def q(self, s):
                return s

            def call(self, *a, **k):
                return self.r
        self.assertTrue(cm.post(M({}), "!r", {}))
        self.assertTrue(cm.post(M({"event_id": "$x"}), "!r", {}))
        self.assertFalse(cm.post(M(None), "!r", {}))


# ---------------------------------------------------------------- tail / logs
class TestTailLogs(Base):
    def setUp(self):
        super().setUp()
        self.proj = Path("/p/a")
        self.patch(cm, "resolve_target", lambda a: self.proj)
        self.patch(cm, "find_running", lambda p: 3)
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%4", "0:a"))
        self.text = "\n".join(f"line{i}" for i in range(300))
        self.cap_args = []
        self.patch(cm, "capture_pane",
                   lambda pane, history=0, ansi=True: self.cap_args.append((pane, history, ansi)) or (False, self.text))

    def test_tail_clamp(self):
        out = run_out(cm.cmd_tail, ["a"])[0].splitlines()
        self.assertEqual((len(out), out[0], out[-1]), (40, "line260", "line299"))
        self.assertEqual(len(run_out(cm.cmd_tail, ["a", "500"])[0].splitlines()), 200)
        self.assertEqual(len(run_out(cm.cmd_tail, ["a", "0"])[0].splitlines()), 1)
        self.assertEqual(self.cap_args[0], ("%4", 400, False))
        for bad in (["a", "x"], ["a", "-1"], [], ["a", "1", "2"]):
            self.assertEqual(run_out(cm.cmd_tail, bad)[2], 1, bad)

    def test_capture_pane_argv(self):
        self.patch(cm, "capture_pane", ORIG_CAPTURE_PANE)
        self.tmux.handlers["display-message"] = CP("0\n")
        self.tmux.handlers["capture-pane"] = CP("hi")
        self.assertEqual(cm.capture_pane("%4", history=400, ansi=False), (False, "hi"))
        self.assertEqual(self.tmux.calls[-1], ("capture-pane", "-p", "-t", "%4", "-S", "-400"))
        cm.capture_pane("%4")
        self.assertEqual(self.tmux.calls[-1], ("capture-pane", "-e", "-p", "-t", "%4"))
        self.tmux.handlers["display-message"] = CP("1\n")
        self.assertTrue(cm.capture_pane("%4")[0])
        self.tmux.handlers["display-message"] = CP("", 1)
        self.assertIsNone(cm.capture_pane("%4"))

    def test_tail_not_running(self):
        self.patch(cm, "find_running", lambda p: None)
        self.assertEqual(run_out(cm.cmd_tail, ["a"])[2], 1)

    def test_scrub(self):
        S = cm.scrub
        for secret in ("syt_abcDEF_123-x", "sk-ant-api03-AbC_d-e"):
            self.assertNotIn(secret, S(f"token {secret} end"))
        self.assertNotIn("abc123", S("access_token=abc123"))
        self.assertNotIn("abc123", S("ACCESS_TOKEN: abc123"))
        self.assertNotIn("abc123", S("Authorization: Bearer abc123"))
        self.assertEqual(S("nothing here"), "nothing here")
        self.assertIn("***", S("syt_x"))

    def test_logs_daemon_file_scrubbed(self):
        f = self.tmp / "d.log"
        f.write_text("\n".join(f"l{i} syt_secretvalue" for i in range(100)) + "\n")
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_DAEMON_LOG": str(f)}):
            out = run_out(cm.cmd_logs, [])[0]
        self.assertEqual(len(out.splitlines()), 40)
        self.assertNotIn("secretvalue", out)
        self.assertIn("l99", out)

    def test_logs_journalctl_argv(self):
        seen = []
        self.patch(cm.subprocess, "run",
                   lambda argv, **k: seen.append((argv, k.get("timeout"))) or CP("journal sk-ant-zzz"))
        out = run_out(cm.cmd_logs, ["daemon"])[0]
        self.assertEqual(seen, [(["journalctl", "--user", "-u", "claude-matrix", "-n", "40", "--no-pager"], 15)])
        self.assertNotIn("zzz", out)

    def test_logs_restart_and_pane(self):
        cm.RESTART_LOG.write_text("old\n" * 5000 + "last line\n")
        out = run_out(cm.cmd_logs, ["restart"])[0].splitlines()
        self.assertEqual((len(out), out[-1]), (40, "last line"))
        self.assertEqual(len(run_out(cm.cmd_logs, ["a"])[0].splitlines()), 40)
        self.assertEqual(run_out(cm.cmd_logs, ["a", "b"])[2], 1)
        self.assertEqual(run_out(cm.cmd_logs, ["--x"])[2], 1)

    def test_logs_restart_missing_is_friendly(self):
        out, err, code = run_out(cm.cmd_logs, ["restart"])
        self.assertIsNone(code)
        self.assertEqual(out.strip(), "(no restart log yet)")


# ---------------------------------------------------------------- scope / isolation guards
class TestScope(Base):
    def setUp(self):
        super().setUp()
        self.root = self.tmp  # CHANNELS_DIR (tmp/channels) is under it
        self.env = {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest", "CLAUDE_MATRIX_SCOPE_ROOT": str(self.root),
                    "CLAUDE_MATRIX_TMUX_SOCKET": "cmtest"}

    def scoped(self, **over):
        env = {**self.env, **over}
        return mock.patch.dict(os.environ, {k: v for k, v in env.items() if v is not None})

    def outside_dir(self):
        d = Path(tempfile.mkdtemp(prefix="cmout-")).resolve()
        rmtree_later(self, d)
        return d

    def test_check_scope_unset_is_noop(self):
        self.assertIsNone(cm.check_scope())
        self.assertFalse(cm.scope_active())

    def test_check_scope_ok(self):
        with self.scoped():
            self.assertIsNone(cm.check_scope())
            self.assertTrue(cm.bot_commander_ok())

    def dies(self, **over):
        with self.scoped(**over):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.check_scope()
            self.assertFalse(cm.bot_commander_ok())

    def test_session_without_socket_dies(self):
        # the "layer 2 alone" case: unit test only, never live
        env = dict(self.env)
        env.pop("CLAUDE_MATRIX_TMUX_SOCKET")
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.check_scope()

    def test_default_or_empty_socket_dies(self):
        self.dies(CLAUDE_MATRIX_TMUX_SOCKET="default")
        self.dies(CLAUDE_MATRIX_TMUX_SOCKET="")

    def test_partial_config_dies(self):
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_ROOT": str(self.root), "CLAUDE_MATRIX_TMUX_SOCKET": "cmtest"}):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.check_scope()
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest", "CLAUDE_MATRIX_TMUX_SOCKET": "cmtest"}):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.check_scope()

    def test_channels_outside_root_dies(self):
        self.dies(CLAUDE_MATRIX_SCOPE_ROOT=str(self.outside_dir()))

    def test_real_state_dir_refused(self):
        with self.scoped(CLAUDE_MATRIX_SCOPE_ROOT=str(Path.home())):
            with mock.patch.object(cm, "CHANNELS_DIR", REAL_DIR):  # only compared, never written
                self.assertIn("real state dir", cm.scope_problem())

    def test_tmux_session_mismatch_dies(self):
        self.dies(CLAUDE_MATRIX_TMUX_SESSION="0")

    def make_world(self):
        proj = self.root / "proj"
        outside = self.outside_dir()
        for n in "abd":
            (proj / n).mkdir(parents=True, exist_ok=True)
        self.outside = outside
        self.session_proc(1001, 1000, proj / "a")   # A: scoped session, under root
        self.session_proc(2001, 2000, proj / "b")   # B: other tmux session "0"
        self.session_proc(3001, 1, proj / "c")      # C: no pane
        self.session_proc(4001, 4000, outside)      # D: scoped session but cwd outside root
        for p in (1000, 2000, 4000):
            self.mkproc(p, 1)
        self.panes = {1000: ("%1", "cmtest:a"), 2000: ("%2", "0:b"), 4000: ("%4", "cmtest:d")}
        self.patch(cm, "pane_map", lambda: self.panes)
        return proj

    def test_find_all_running_filter(self):
        proj = self.make_world()
        self.assertEqual(set(cm.find_all_running()), {proj / "a", proj / "b", proj / "c", self.outside})
        with self.scoped():
            self.assertEqual(cm.find_all_running(), {proj / "a": 1001})

    def test_self_project_scoped(self):
        proj = self.make_world()
        self.patch(cm.os, "getpid", lambda: 1001)
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SELF": str(self.outside)}):
            self.assertEqual(cm.self_project(), self.outside)  # unscoped: believed
            with self.scoped():
                self.assertIsNone(cm.self_project())  # scoped: outside pid never believed
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SELF": str(proj / "a")}):
            with self.scoped():
                self.assertEqual(cm.self_project(), proj / "a")
        self.mkproc(1500, 1001)
        self.patch(cm.os, "getpid", lambda: 1500)
        with self.scoped():
            self.assertEqual(cm.self_project(), proj / "a")
        self.mkproc(2500, 2001)
        self.patch(cm.os, "getpid", lambda: 2500)
        with self.scoped():
            self.assertIsNone(cm.self_project())  # inside session "0": not ours
        self.mkproc(4500, 4001)
        self.patch(cm.os, "getpid", lambda: 4500)
        with self.scoped():
            self.assertIsNone(cm.self_project())  # cwd outside the root

    def test_resolve_target_refuses_outside_root(self):
        outside = self.outside_dir()
        self.assertEqual(cm.resolve_target(str(outside)), outside)
        with self.scoped():
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.resolve_target(str(outside))
            inside = self.root / "proj"
            inside.mkdir()
            self.assertEqual(cm.resolve_target(str(inside)), inside)

    def test_lookup_name_filters(self):
        cm.register("/real/proj/x", "0", [])
        cm.register(str(self.root / "proj" / "y"), "0", [])
        self.assertEqual(cm.lookup_name("x"), Path("/real/proj/x"))
        with self.scoped():
            self.assertIsNone(cm.lookup_name("x"))
            self.assertEqual(cm.lookup_name("y"), self.root / "proj" / "y")

    def test_spawn_refuses_outside_root(self):
        outside = self.outside_dir()
        called = []
        self.patch(cm, "do_spawn", lambda *a, **k: called.append(1))
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        with self.scoped():
            _, _, code = run_out(cm.spawn, [str(outside)])
        self.assertEqual(code, 1)
        self.assertEqual(called, [])

    def test_do_spawn_refuses_outside_root(self):
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        with self.scoped():
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.do_spawn(self.tmp.parent)
        self.assertEqual(self.tmux.calls, [])

    def test_cleanup_stale_windows_ignores_other_sessions(self):
        self.tmux.handlers["list-panes"] = CP("%1\t0\tx\t1\n%2\tcmtest\tx\t1\n")
        cleaned = []
        self.patch(cm, "cleanup_window", lambda pane: cleaned.append(pane))
        cm.cleanup_stale_windows(Path("/p/x"))
        self.assertEqual(cleaned, ["%1", "%2"])
        cleaned.clear()
        with self.scoped():
            cm.cleanup_stale_windows(Path("/p/x"))
        self.assertEqual(cleaned, ["%2"])

    def test_pick_tmux_session_scoped(self):
        with self.scoped():
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.pick_tmux_session("0")
            self.assertEqual(self.tmux.calls, [])  # refused before any tmux call
            self.tmux.handlers["has-session"] = CP("")
            self.assertEqual(cm.pick_tmux_session(None), "cmtest")

    def test_install_service_dies_in_scope(self):
        ran = []
        self.patch(cm.subprocess, "run", lambda *a, **k: ran.append(a))
        with self.scoped(), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cm.install_service([])
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_ROOT": "/x"}), self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            cm.install_service([])
        self.assertEqual(ran, [])

    def test_main_checks_scope_first(self):
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest"}):
            self.patch(sys, "argv", ["cm", "status"])
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.main()
        self.assertEqual(self.tmux.calls, [])

    def test_daemon_checks_scope_before_anything(self):
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_SCOPE_TMUX_SESSION": "cmtest"}):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.daemon([])
        self.assertFalse((self.chan / "daemon.lock").exists())

    def test_tmux_argv_socket_and_log(self):
        seen = []
        log = self.tmp / "tmux.log"
        with mock.patch.object(cm.subprocess, "run", lambda argv, **k: seen.append(argv) or CP("")):
            ORIG_TMUX("list-panes")
            self.assertEqual(seen[-1], ["tmux", "list-panes"])
            with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_TMUX_SOCKET": "cmtest", "CLAUDE_MATRIX_TMUX_LOG": str(log)}):
                ORIG_TMUX("send-keys", "-t", "%1", "-l", "--", "a b")
            self.assertEqual(seen[-1], ["tmux", "-L", "cmtest", "send-keys", "-t", "%1", "-l", "--", "a b"])
            with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_TMUX_SOCKET": "/tmp/x/sock"}):
                ORIG_TMUX("ls")
            self.assertEqual(seen[-1][:3], ["tmux", "-S", "/tmp/x/sock"])
        self.assertIn("tmux -L cmtest send-keys -t %1 -l -- 'a b'", log.read_text().splitlines()[0])

    def test_project_in_root(self):
        self.assertTrue(cm.project_in_root("/anything"))
        with self.scoped():
            self.assertFalse(cm.project_in_root("/anything"))
            self.assertFalse(cm.project_in_root(str(self.root) + "-evil/x"))
            self.assertTrue(cm.project_in_root(self.root / "proj" / "a"))

    def test_all_projects_scoped(self):
        cm.register("/real/x", "0", [])
        cm.register(str(self.root / "proj" / "y"), "0", [])
        self.patch(cm, "find_all_running", lambda: {})
        with self.scoped():
            self.assertEqual(cm.all_projects(), [self.root / "proj" / "y"])

    def test_daemon_mode_known_projects_only(self):
        d = self.outside_dir()
        with mock.patch.dict(os.environ, {"CLAUDE_MATRIX_FROM_DAEMON": "1"}):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cm.resolve_target(str(d))  # arbitrary path from the daemon: refused
            cm.register(d, "0", [])
            self.assertEqual(cm.resolve_target(str(d)), d)


# ---------------------------------------------------------------- ported from /tmp/t.py
class TestPorted(Base):
    def test_wait_ready_noconv(self):
        self.patch(cm.time, "sleep", lambda x: None)

        def mk(text):
            return lambda *a, check=True: CP(text)
        self.patch(cm, "tmux", mk("No conversation found to continue\nChannels (experimental)"))
        self.patch(cm, "claude_in_pane", lambda pane: True)
        self.assertEqual(cm.wait_ready("%1", "l", Path("/x"), True), "ready")
        self.patch(cm, "claude_in_pane", lambda pane: False)
        self.assertEqual(cm.wait_ready("%1", "l", Path("/x"), True), "noconv")
        self.patch(cm, "tmux", mk("No conversation found\nChannels (experimental)"))
        self.assertEqual(cm.wait_ready("%1", "l", Path("/x"), True), "ready")

    def test_session_pane_and_find(self):
        self.mkproc(100, 1)
        self.mkproc(200, 100)
        self.session_proc(300, 200, self.tmp)
        self.mkproc(301, 100, b"vim\0")
        self.assertEqual(cm.proc_ppid(300), 200)
        self.assertEqual(cm.find_all_running(), {self.tmp: 300})
        self.assertEqual(cm.session_pane(300, {100: ("@1", "0:w")}), ("@1", "0:w"))
        self.assertIsNone(cm.session_pane(301, {999: ("@1", "0:w")}))

    def test_unit_text(self):
        u = cm.unit_text("/a b/claude-matrix", '/x:/y "q"%', "/h")
        self.assertIn('ExecStart="/a b/claude-matrix" daemon', u)
        self.assertIn('Environment="PATH=/x:/y \\"q\\"%%"', u)
        self.assertNotIn("network-online", u)

    def test_graceful_exit_refuses_non_idle(self):
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%9", "0:w"))
        self.patch(cm, "classify", lambda pane: "draft")
        self.assertEqual(cm.graceful_exit(5), "draft")
        self.assertEqual(self.tmux.sent(), [])

    def test_main_passthrough(self):
        class FM:
            bot = "@b:s"

            def __init__(s, env):
                pass

            def space(s, env):
                return None

            def resolve(s, r):
                return r

            def join(s, r):
                pass

            def prepare_room(s, *a):
                pass

            def create(s, *a):
                return "!new:s"
        got = {}
        self.patch(cm, "load_env", lambda: {})
        self.patch(cm, "Matrix", FM)
        self.patch(cm, "load_owners", lambda: ["@u:s"])
        self.patch(cm, "project_dir", lambda cwd=None: Path("/proj"))
        self.patch(cm, "load_rooms", lambda: {"/proj": {"room_id": "!old:s"}})
        self.patch(cm, "save_rooms", lambda r: got.setdefault("saved", r))
        self.patch(cm.os, "execvpe", lambda f, cmd, env: got.update(cmd=cmd, env=env))
        self.patch(cm, "PLUGIN_DIR", SCRIPT.parent.parent / "plugins/matrix-channel")
        self.patch(sys, "argv", ["cm", "--continue", "--room", "!r:s", "--model", "x", "--new-room", "--", "--room", "hi"])
        (self.chan / "exit").mkdir()
        cm.exit_file(Path("/proj")).write_text("137\n")
        cm.main()
        self.assertFalse(cm.exit_file(Path("/proj")).exists())  # every start path forgets the previous exit code
        self.assertEqual(got["cmd"][5:], ["--continue", "--model", "x", "--", "--room", "hi"])
        self.assertEqual(got["env"]["MATRIX_ROOM_IDS"], "!r:s")


# ================================================================ PHASE B: wrapper, state machine, watcher
import subprocess
import textwrap


class TestExitFile(Base):
    def test_path_and_hash(self):
        a, b = cm.exit_file(Path("/p/a")), cm.exit_file(Path("/p/b"))
        self.assertEqual(a.parent, self.chan / "exit")
        self.assertNotEqual(a, b)
        self.assertEqual(a, cm.exit_file("/p/a"))
        self.assertEqual(len(a.name), 16)

    def test_read_exit_code(self):
        p = Path("/p/a")
        self.assertIsNone(cm.read_exit_code(p))
        (self.chan / "exit").mkdir()
        f = cm.exit_file(p)
        for txt, want in (("137\n", 137), ("0\n", 0), (" 3 ", 3), ("", None), ("abc", None), ("999", None),
                          ("-1", None), ("1\n2\n", None), ("256", None), ("255", 255)):
            f.write_text(txt)
            got = cm.read_exit_code(p)
            self.assertEqual(got[0] if got else None, want, txt)
        f.write_text("1\n")
        self.assertAlmostEqual(cm.read_exit_code(p)[1], f.stat().st_mtime)

    def test_clear(self):
        p = Path("/p/a")
        (self.chan / "exit").mkdir()
        cm.exit_file(p).write_text("1\n")
        Path(str(cm.exit_file(p)) + ".tmp").write_text("2")
        cm.clear_exit_file(p)
        self.assertEqual(os.listdir(self.chan / "exit"), [])
        cm.clear_exit_file(p)  # idempotent


class TestLaunchCmd(Base):
    """The wrapper string, run for real under bash with a FAKE claude in a temp dir (no tmux, no real claude)."""

    def fake(self, body):
        f = self.tmp / "fakebin"
        f.write_text("#!/bin/bash\n" + textwrap.dedent(body))
        f.chmod(0o755)
        return f

    def run_wrapper(self, project, parts, exitfile, env_extra=None, shell="/bin/true"):
        cmd = cm.launch_cmd(project, parts, exitfile)
        env = {"PATH": os.environ["PATH"], **(env_extra or {})}
        if shell:
            env["SHELL"] = shell
        return subprocess.run(["bash", "-c", cmd], cwd="/", env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)

    def test_string_shape(self):
        s = cm.launch_cmd(Path("/p/a b"), ["/x/cm", "--continue", "--", "hi there"], self.chan / "exit" / "abc")
        self.assertTrue(s.startswith("cd '/p/a b' && /x/cm --continue -- 'hi there'; rc=$?; "))
        self.assertIn(f"> {self.chan}/exit/abc.tmp", s)
        self.assertIn("mv -f", s)
        self.assertTrue(s.endswith('exec "${SHELL:-bash}"'))

    def test_exit_codes_recorded_under_bash(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        ef = cm.exit_file(proj)
        fake = self.fake('echo "$PWD" > "$FAKE_OUT/pwd"\nprintf "%s\\n" "$@" > "$FAKE_OUT/argv"\n'
                         'if [ "$FAKE_RC" = kill ]; then kill -9 $$; fi\nexit "$FAKE_RC"\n')
        for rc, want in (("0", 0), ("1", 1), ("130", 130), ("143", 143), ("kill", 137)):
            ef.unlink(missing_ok=True)
            r = self.run_wrapper(proj, [str(fake), "--continue", "a"], ef, {"FAKE_RC": rc, "FAKE_OUT": str(self.tmp)})
            self.assertEqual(r.returncode, 0, (rc, r.stderr))  # ended in the (fake, instantly exiting) shell
            self.assertEqual(ef.read_text(), f"{want}\n", rc)
            self.assertEqual(cm.read_exit_code(proj)[0], want)
        self.assertEqual((self.tmp / "pwd").read_text().strip(), str(proj))
        self.assertEqual((self.tmp / "argv").read_text().split("\n")[:-1], ["--continue", "a"])
        self.assertEqual(sorted(os.listdir(self.chan / "exit")), [ef.name])  # no tmp leftovers

    def test_hostile_quoting_roundtrip(self):
        proj = self.tmp / "we ird'dir $(touch pwned);x"
        proj.mkdir()
        nasty = ["--model", "a b", "$(touch pwned)", "`id`", "x;y", "it's", "--", "p\"q\\ $HOME"]
        fake = self.fake('printf "%s\\0" "$@" > "$FAKE_OUT/argv0"\nexit 7\n')
        r = self.run_wrapper(proj, [str(fake), *nasty], cm.exit_file(proj), {"FAKE_OUT": str(self.tmp)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "argv0").read_text().split("\0")[:-1], nasty)
        self.assertEqual(cm.read_exit_code(proj)[0], 7)
        self.assertFalse((self.tmp / "pwned").exists() or (proj / "pwned").exists() or Path("/pwned").exists())

    def test_ends_with_shell_even_without_SHELL(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        fake = self.fake("exit 2\n")
        r = self.run_wrapper(proj, [str(fake)], cm.exit_file(proj), shell=None)  # falls back to `bash` (stdin EOF)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(cm.read_exit_code(proj)[0], 2)

    def test_exec_replaces_wrapper_with_shell(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        fake = self.fake("exit 0\n")
        sh = self.tmp / "marker-shell"
        sh.write_text('#!/bin/bash\necho "shell-ran $0 ppid-is-wrapper-pid:$$" > "$FAKE_OUT/shell"\n')
        sh.chmod(0o755)
        self.run_wrapper(proj, [str(fake)], cm.exit_file(proj), {"FAKE_OUT": str(self.tmp)}, shell=str(sh))
        self.assertIn("shell-ran", (self.tmp / "shell").read_text())

    def test_failed_cd_records_failure(self):
        ef = self.chan / "exit" / "zz"
        r = self.run_wrapper(self.tmp / "missing", ["/bin/true"], ef)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(ef.read_text(), "1\n")  # cd failed: not an intentional exit

    def test_launch_window_wiring(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        (self.chan / "exit").mkdir()
        cm.exit_file(proj).write_text("137\n")
        seen = {}

        def new_window(a):
            seen["stale_present_at_new_window"] = cm.exit_file(proj).exists()
            seen["cmd"] = a[-1]
            return CP("@7 %7\n")
        self.tmux.handlers["new-window"] = new_window
        wid, pane, label = cm.launch_window(proj, "0", ["--model", "opus"], "do it", True)
        self.assertEqual((wid, pane), ("@7", "%7"))
        self.assertFalse(seen["stale_present_at_new_window"])  # removed in Python right before new-window
        parts = [os.path.realpath(SCRIPT), "--continue", "--model", "opus", "--", cm.with_room_hint("do it")]
        self.assertEqual(seen["cmd"], cm.launch_cmd(proj, parts, cm.exit_file(proj)))
        opts = [c for c in self.tmux.calls if c[0] == "set-option"]
        self.assertIn(("set-option", "-w", "-t", "@7", "@claude-matrix", "1"), opts)
        self.assertIn(("set-option", "-w", "-t", "@7", "@claude-matrix-exitfile", "1"), opts)

    def test_launch_window_arg_placement(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        got = []
        orig = cm.launch_cmd
        self.patch(cm, "launch_cmd", lambda p, parts, ef: got.append(parts) or orig(p, parts, ef))
        self.tmux.handlers["new-window"] = CP("@1 %1\n")
        script = os.path.realpath(SCRIPT)
        cm.launch_window(proj, "0", [], None, False)
        cm.launch_window(proj, "0", ["--x"], None, True)
        cm.launch_window(proj, "0", ["--x"], "hello", False)
        self.assertEqual(got, [[script], [script, "--continue", "--x"], [script, "--x", "--", cm.with_room_hint("hello")]])

    def test_room_hint_appended_once(self):
        out = cm.with_room_hint("hi there\n")
        self.assertEqual(out, "hi there\n\n" + cm.ROOM_HINT)
        self.assertIn("$MATRIX_ROOM_IDS", out)
        self.assertEqual(cm.with_room_hint(out), out)  # idempotent
        self.assertIsNone(cm.with_room_hint(None))
        self.assertEqual(cm.with_room_hint(""), "")

    def test_server_instructions_cover_silent_turn_reminder(self):
        src = (Path(SCRIPT).parent.parent / "plugins/matrix-channel/server.ts").read_text(errors="replace")
        self.assertIn("heard from you in a while", src)
        self.assertIn("never end a turn with only an untracked nohup", src)  # idle sessions are not woken for it
        self.assertIn("Call reply with files anyway", src)  # stale saved tool definitions on --continue
        self.assertIn("select:mcp__plugin_matrix_matrix__reply", src)  # deferred tools must be loaded before the first reply
        self.assertIn("text printed only in the terminal never reaches the user", src)


class TestWrapperLifecycleInterplay(Base):
    """claude_in_pane / cleanup_window / cleanup_stale_windows with the wrapper's process tree (shell -> claude)."""

    def tree(self, claude_alive=True):
        self.mkproc(100, 1, b"bash\0-c\0cd x && cm; rc=$?\0")  # the pane's shell (tmux pane_pid)
        if claude_alive:
            self.session_proc(300, 100, self.tmp)
        self.tmux.handlers["list-panes"] = lambda a: CP("100 %1 0:alpha\n") if "pane_pid" in a[3] else CP(
            "%1\t0\talpha\t1\n")

    def test_claude_in_pane(self):
        self.tree(True)
        self.assertTrue(cm.claude_in_pane("%1"))
        self.assertFalse(cm.claude_in_pane("%2"))
        shutil.rmtree(cm.PROC / "300")  # claude exited; the wrapper's `exec $SHELL` window remains
        self.assertFalse(cm.claude_in_pane("%1"))

    def test_cleanup_window_only_when_claude_gone(self):
        self.tmux.handlers["display-message"] = CP("@9 1 1\n")
        self.tree(True)
        cm.cleanup_window("%1")
        self.assertEqual([c for c in self.tmux.calls if c[0] == "kill-window"], [])
        shutil.rmtree(cm.PROC / "300")
        cm.cleanup_window("%1")
        self.assertEqual([c for c in self.tmux.calls if c[0] == "kill-window"], [("kill-window", "-t", "@9")])

    def test_cleanup_window_ignores_unmarked_or_multipane(self):
        self.tree(False)
        for out in ("@9 1 \n", "@9 2 1\n"):
            self.tmux.handlers["display-message"] = CP(out)
            cm.cleanup_window("%1")
        self.assertEqual([c for c in self.tmux.calls if c[0] == "kill-window"], [])

    def test_cleanup_stale_windows_kills_dead_wrapped_window(self):
        self.tree(False)
        self.tmux.handlers["display-message"] = CP("@9 1 1\n")
        cm.cleanup_stale_windows(Path("/somewhere/alpha"))
        self.assertEqual([c for c in self.tmux.calls if c[0] == "kill-window"], [("kill-window", "-t", "@9")])
        self.tmux.calls.clear()
        cm.cleanup_stale_windows(Path("/somewhere/beta"))  # other project: untouched
        self.assertEqual([c for c in self.tmux.calls if c[0] == "kill-window"], [])


# ---------------------------------------------------------------- plan_tick
def ob(key="/p/a", running=False, rc=None, mtime=None, **kw):
    return cm.SessionObs(key=key, name=Path(key).name, running=running, exit_rc=rc,
                         exit_mtime=mtime if mtime is not None else (1000.0 if rc is not None else None), **kw)


class Clock:
    """Drives plan_tick over several ticks of 60 s with one WatchMem."""

    def __init__(self, auto=True, minutes=45, now=10_000.0, mem=None):
        self.mem, self.now, self.auto, self.minutes = mem or cm.WatchMem(), now, auto, minutes

    def tick(self, obs, healthy=True, decide=True, dt=60.0):
        self.now += dt
        cfg = {"auto_recover": self.auto, "busy_alert_minutes": self.minutes, "decide": decide}
        return cm.plan_tick(self.mem, obs, self.now, cfg, healthy)


def kinds(acts):
    return [a[0] for a in acts]


def notes(acts):
    return [a[1] for a in acts if a[0] == "notify"]


class TestPlanTickRecover(unittest.TestCase):
    def test_running_nothing(self):
        c = Clock()
        for _ in range(3):
            self.assertEqual(c.tick([ob(running=True, state="idle")]), [])

    def test_crash_codes_recover_after_two_ticks(self):
        for rc in (137, 143, 1, 2, 255):
            c = Clock()
            self.assertEqual(c.tick([ob(rc=rc)]), [], rc)  # first sight: debounce
            acts = c.tick([ob(rc=rc)])
            self.assertEqual(acts, [("recover", "/p/a")], rc)
            self.assertEqual(c.mem.attempts["/p/a"], [c.now])

    def test_flapping_never_recovers(self):
        c = Clock()
        self.assertEqual(c.tick([ob(rc=137)]), [])
        self.assertEqual(c.tick([ob(running=True, state="idle")]), [])  # up again: debounce resets
        self.assertEqual(c.tick([ob(rc=137)]), [])
        self.assertEqual(c.tick([ob(running=True, state="idle")]), [])
        self.assertEqual(c.tick([ob(rc=137)]), [])
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])

    def test_lock_busy_tick_does_not_count(self):
        c = Clock()
        self.assertEqual(c.tick([ob(rc=137)], decide=False), [])
        self.assertEqual(c.tick([ob(rc=137)]), [])  # this is the FIRST decided tick
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])

    def test_clean_exits_notice_once_never_recover(self):
        for rc in (0, 129, 130):
            c = Clock()
            self.assertEqual(c.tick([ob(rc=rc, mtime=500.0)]), [])
            acts = c.tick([ob(rc=rc, mtime=500.0)])
            self.assertEqual(kinds(acts), ["note_exit", "notify"], rc)
            self.assertEqual(acts[0], ("note_exit", "/p/a", 500.0))
            self.assertIn(f"a exited (code {rc}); not auto-recovering", acts[1][1])
            self.assertIn("startup_up will start it unless you !pause a or !stop a", acts[1][1])
            for _ in range(4):
                self.assertEqual(c.tick([ob(rc=rc, mtime=500.0)]), [])
            self.assertNotIn("recover", kinds(acts))

    def test_clean_exit_not_renotified_after_daemon_restart(self):
        c = Clock()
        c.tick([ob(rc=0, mtime=500.0)])
        self.assertEqual(len(notes(c.tick([ob(rc=0, mtime=500.0)]))), 1)
        saved = cm.dump_watch(c.mem, c.now)
        c2 = Clock(mem=cm.load_watch_mem(json.loads(json.dumps(saved))), now=c.now)  # "restart": fresh memory
        c2.tick([ob(rc=0, mtime=500.0)])
        self.assertEqual(c2.tick([ob(rc=0, mtime=500.0)]), [])
        got = notes(c2.tick([ob(rc=0, mtime=777.0)])) + notes(c2.tick([ob(rc=0, mtime=777.0)]))
        self.assertEqual(len(got), 1)  # a NEW exit event (new mtime): announced exactly once

    def test_unknown_exit_one_notice_no_respawn(self):
        c = Clock()
        self.assertEqual(c.tick([ob()]), [])
        acts = c.tick([ob()])
        self.assertEqual(notes(acts), ["a is down (exit unknown); !up a"])
        self.assertNotIn("recover", kinds(acts))
        for _ in range(5):
            self.assertEqual(c.tick([ob()]), [])

    def test_unknown_exit_predates_tracking_text(self):
        c = Clock()
        c.tick([ob(wrapped=False)])
        self.assertEqual(notes(c.tick([ob(wrapped=False)])),
                         ["a is down (exit unknown); !up a (window predates exit tracking)"])

    def test_unknown_not_repeated_after_restart_but_again_after_new_episode(self):
        c = Clock()
        c.tick([ob()])
        c.tick([ob()])
        c2 = Clock(mem=cm.load_watch_mem(cm.dump_watch(c.mem, c.now)), now=c.now)
        c2.tick([ob()])
        self.assertEqual(c2.tick([ob()]), [])
        c2.tick([ob(running=True, state="idle")])  # it ran again...
        c2.tick([ob()])
        self.assertEqual(len(notes(c2.tick([ob()]))), 1)  # ...and went down unknown again: new episode

    def test_auto_recover_off(self):
        c = Clock(auto=False)
        for _ in range(4):
            self.assertEqual(c.tick([ob(rc=137)]), [])
        self.assertEqual(c.mem.attempts, {})
        # informational notices (exit 0 / unknown) are independent of the kill switch
        c = Clock(auto=False)
        c.tick([ob(rc=0), ob("/p/b")])
        self.assertEqual(len(notes(c.tick([ob(rc=0), ob("/p/b")]))), 2)

    def test_paused_and_attention_never_acted_on(self):
        for kw in ({"paused": True}, {"attention": True}, {"paused": True, "attention": True}):
            for rc in (137, 0, None):
                c = Clock()
                for _ in range(4):
                    self.assertEqual(c.tick([ob(rc=rc, **kw)]), [], (kw, rc))
        c = Clock()  # paused then resumed: debounce starts fresh, then recovery
        c.tick([ob(rc=137, paused=True)])
        c.tick([ob(rc=137, paused=True)])
        self.assertEqual(c.tick([ob(rc=137)]), [])
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])

    def test_unregistered_forgotten(self):
        c = Clock()
        c.tick([ob(rc=137), ob("/p/b", rc=137)])
        self.assertEqual(c.tick([ob("/p/b", rc=137)]), [("recover", "/p/b")])
        self.assertNotIn("/p/a", c.mem.first_down)
        self.assertNotIn("/p/a", c.mem.attempts)
        c.mem.attempts["/p/b"] = [1.0]
        c.tick([])  # unreadable registry snapshot must not wipe the budgets
        self.assertEqual(c.mem.attempts["/p/b"], [1.0])

    def test_unhealthy_sync_no_recovery_no_attempt(self):
        c = Clock()
        c.tick([ob(rc=137)], healthy=False)
        for _ in range(3):
            self.assertEqual(c.tick([ob(rc=137)], healthy=False), [])
        self.assertEqual(c.mem.attempts, {})
        self.assertEqual(kinds(c.tick([ob(rc=137)], healthy=True)), ["recover"])  # debounce already satisfied
        self.assertEqual(len(c.mem.attempts["/p/a"]), 1)


class TestPlanTickRateLimit(unittest.TestCase):
    def crash_cycle(self, c, n=1):
        """down for 2 ticks (recover on 2nd), then back up for one tick."""
        out = []
        for _ in range(n):
            c.tick([ob(rc=137)])
            out.append(c.tick([ob(rc=137)]))
            c.tick([ob(running=True, state="idle")])
        return out

    def test_three_then_give_up_once(self):
        c = Clock()
        first3 = self.crash_cycle(c, 3)
        self.assertEqual([kinds(a) for a in first3], [["recover"]] * 3)
        c.tick([ob(rc=137)])
        acts = c.tick([ob(rc=137)])
        self.assertEqual(kinds(acts), ["set_attention", "notify"])
        self.assertEqual(acts[0][:2], ("set_attention", "/p/a"))
        self.assertRegex(acts[0][2], r"^crash loop \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(acts[1][1], "giving up on a (crash loop: 3 recoveries in 1h). use !up a or !resume a")
        # flagged: nothing more, for as long as it stays down
        for _ in range(6):
            self.assertEqual(c.tick([ob(rc=137, attention=True)]), [])

    def test_two_attempts_still_recover(self):
        c = Clock()
        self.crash_cycle(c, 2)
        c.tick([ob(rc=137)])
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])

    def test_attempts_roll_off(self):
        c = Clock()
        self.crash_cycle(c, 3)
        c.now += 3600  # the first three are now outside the rolling hour
        c.tick([ob(rc=137)])
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])
        self.assertEqual(len(c.mem.attempts["/p/a"]), 1)

    def test_partial_roll_off(self):
        c = Clock()
        self.crash_cycle(c, 1)  # attempt at t0
        c.now += 1800
        self.crash_cycle(c, 2)
        c.now += 1790  # first attempt is now > 3600 s old, the other two are not
        c.tick([ob(rc=137)])
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])
        self.assertEqual(len(c.mem.attempts["/p/a"]), 3)

    def test_operator_clearing_attention_resets_budget(self):
        c = Clock()
        self.crash_cycle(c, 3)
        c.tick([ob(rc=137)])
        c.tick([ob(rc=137)])  # gave up
        c.tick([ob(rc=137, attention=True)])  # flag visible
        self.assertEqual(len(c.mem.attempts["/p/a"]), 3)
        c.tick([ob(rc=137)])  # operator cleared it (e.g. !resume) but did not start it
        self.assertNotIn("/p/a", c.mem.attempts)
        self.assertEqual(kinds(c.tick([ob(rc=137)])), ["recover"])

    def test_budget_survives_daemon_restart(self):
        c = Clock()
        self.crash_cycle(c, 3)
        c2 = Clock(mem=cm.load_watch_mem(json.loads(json.dumps(cm.dump_watch(c.mem, c.now)))), now=c.now)
        c2.tick([ob(rc=137)])
        self.assertEqual(kinds(c2.tick([ob(rc=137)])), ["set_attention", "notify"])

    def test_flag_seen_after_restart_still_resets_on_clear(self):
        c = Clock()  # fresh daemon sees an already-flagged session, later cleared
        c.mem.attempts["/p/a"] = [c.now, c.now]
        c.tick([ob(rc=137, attention=True)])
        c.tick([ob(rc=137)])
        self.assertNotIn("/p/a", c.mem.attempts)


class TestRecoverOutcome(unittest.TestCase):
    def setUp(self):
        self.mem = cm.WatchMem()
        self.mem.attempts["/p/a"] = [1.0]

    def out(self, ok, text, alive=False):
        return cm.recover_outcome(self.mem, "/p/a", "a", 137, ok, text, alive)

    def test_ready_and_trust(self):
        self.assertEqual(self.out(True, "claude-matrix: spawned x\nrecovered: ready\n"), "a crashed (exit 137); auto-recovered")
        self.assertEqual(self.out(True, "recovered: trust"), "a crashed (exit 137); auto-recovered (waiting on trust prompt)")
        self.assertEqual(self.mem.attempts["/p/a"], [1.0])

    def test_timeout_is_failure_unless_alive(self):
        self.assertIn("failed (1/3)", self.out(True, "warning\nrecovered: timeout"))
        self.assertEqual(self.out(True, "recovered: timeout", alive=True),
                         "a crashed (exit 137); auto-recovered (slow to start)")
        self.assertEqual(self.mem.attempts["/p/a"], [1.0])  # the attempt stays counted either way

    def test_skipped_refunds_attempt(self):
        for why in ("running", "paused", "lifecycle busy", "not registered", "needs attention"):
            self.mem.attempts["/p/a"] = [1.0, 2.0]
            self.assertIsNone(self.out(True, f"noise\nskipped: {why}\n"))
            self.assertEqual(self.mem.attempts["/p/a"], [1.0])

    def test_failure_notice(self):
        self.mem.attempts["/p/a"] = [1.0, 2.0]
        self.assertEqual(self.out(False, "failed: tmux new-window failed: x\n"),
                         "auto-recover of a failed (2/3): tmux new-window failed: x")
        self.assertEqual(self.mem.attempts["/p/a"], [1.0, 2.0])
        self.assertIn("failed (2/3): a timed out", self.out(False, "a timed out"))
        self.assertIn("(2/3): no output", self.out(False, ""))

    def test_only_last_line_is_parsed(self):
        # a "recovered: ready" earlier in the output must not win over a later failure line
        self.assertIn("failed (1/3): boom", self.out(False, "recovered: ready\nfailed: boom"))
        self.assertIsNone(self.out(True, "recovered: ready\nskipped: running"))


class TestPlanTickBreaker(unittest.TestCase):
    A, B, C = "/p/a", "/p/b", "/p/c"

    def down(self, *keys):
        return [ob(k, rc=137) for k in keys]

    def test_three_simultaneous_open_breaker(self):
        c = Clock()
        c.tick(self.down(self.A, self.B, self.C))
        acts = c.tick(self.down(self.A, self.B, self.C))
        self.assertEqual(kinds(acts), ["breaker", "notify"])
        self.assertEqual(acts[0], ("breaker", c.now + 1800))
        self.assertEqual(acts[1][1], "recovery paused: 3 sessions went down within 10 min (a, b, c); use !up")
        self.assertEqual(c.mem.attempts, {})
        for _ in range(5):  # open: nothing, no repeat notice
            self.assertEqual(c.tick(self.down(self.A, self.B, self.C)), [])

    def test_two_sessions_do_not_open(self):
        c = Clock()
        c.tick(self.down(self.A, self.B))
        acts = c.tick(self.down(self.A, self.B))
        self.assertEqual(kinds(acts), ["recover", "recover"])

    def test_staggered_third_opens_before_recovering(self):
        c = Clock()
        c.tick(self.down(self.A))
        self.assertEqual(kinds(c.tick(self.down(self.A))), ["recover"])
        run = [ob(self.A, running=True, state="idle")]
        c.tick(run)
        c.tick(run + self.down(self.B))
        self.assertEqual(kinds(c.tick(run + self.down(self.B))), ["recover"])
        run = [ob(self.A, running=True, state="idle"), ob(self.B, running=True, state="idle")]
        c.tick(run + self.down(self.C))
        acts = c.tick(run + self.down(self.C))
        self.assertEqual(kinds(acts), ["breaker", "notify"])
        self.assertIn("(a, b, c)", acts[1][1])

    def test_old_crashes_outside_window_do_not_count(self):
        c = Clock()
        c.tick(self.down(self.A))
        c.tick(self.down(self.A))
        c.now += 700
        c.tick([ob(self.A, running=True)])
        c.tick(self.down(self.B, self.C))
        acts = c.tick(self.down(self.B, self.C))
        self.assertEqual(kinds(acts), ["recover", "recover"])

    def test_auto_close_after_30_min_then_recovers(self):
        c = Clock()
        c.tick(self.down(self.A, self.B, self.C))
        c.tick(self.down(self.A, self.B, self.C))
        until = c.mem.breaker_until
        self.assertEqual(c.tick(self.down(self.A, self.B, self.C), dt=1790 - 60), [])  # still open
        acts = c.tick(self.down(self.A, self.B, self.C), dt=until - c.now)
        self.assertEqual(acts[0], ("breaker", 0.0))
        self.assertEqual(sorted(a[1] for a in acts if a[0] == "recover"), [self.A, self.B, self.C])
        self.assertEqual(c.mem.breaker_until, 0.0)

    def test_closes_when_everything_brought_up(self):
        c = Clock()
        c.tick(self.down(self.A, self.B, self.C))
        c.tick(self.down(self.A, self.B, self.C))
        up = [ob(k, running=True, state="idle") for k in (self.A, self.B, self.C)]
        self.assertEqual(c.tick(up), [("breaker", 0.0)])  # !up of all
        self.assertEqual(c.mem.breaker_until, 0.0)
        c.tick(self.down(self.A))  # one crash afterwards recovers normally
        self.assertEqual(kinds(c.tick(self.down(self.A))), ["recover"])

    def test_breaker_persists_across_restart(self):
        c = Clock()
        c.tick(self.down(self.A, self.B, self.C))
        c.tick(self.down(self.A, self.B, self.C))
        c2 = Clock(mem=cm.load_watch_mem(cm.dump_watch(c.mem, c.now)), now=c.now)
        c2.tick(self.down(self.A, self.B, self.C))
        self.assertEqual(c2.tick(self.down(self.A, self.B, self.C)), [])  # still open after the restart

    def test_unhealthy_never_opens_breaker(self):
        c = Clock()
        c.tick(self.down(self.A, self.B, self.C), healthy=False)
        self.assertEqual(c.tick(self.down(self.A, self.B, self.C), healthy=False), [])
        self.assertEqual(c.mem.breaker_until, 0.0)

    def test_breaker_and_other_notices_combine_in_one_message(self):
        c = Clock()
        o = self.down(self.A, self.B, self.C) + [ob("/p/d", rc=0)]
        c.tick(o)
        acts = c.tick(o)
        self.assertEqual(len(notes(acts)), 2)
        self.assertEqual(cm.plain_notice(notes(acts))["body"], "\n".join(notes(acts)))


class TestPlanTickBusy(unittest.TestCase):
    def busy(self, **kw):
        return [ob(running=True, state="busy", **kw)]

    def run_busy(self, c, secs, step=60):
        alerts, t = [], 0
        while t < secs:
            alerts += notes(c.tick(self.busy(), dt=step))
            t += step
        return alerts

    def test_threshold_boundary_and_single_alert(self):
        c = Clock(minutes=45, now=0.0)
        c.mem.busy["/p/a"] = {"since": 0.0, "alerted": False}
        self.assertEqual(notes(c.tick(self.busy(), dt=44 * 60 + 59)), [])  # 44m59
        acts = c.tick(self.busy(), dt=1)  # exactly 45m
        self.assertEqual(notes(acts), ["a busy for 45m00s (!tail a)"])
        for _ in range(10):
            self.assertEqual(notes(c.tick(self.busy())), [])

    def test_rearm_after_idle(self):
        c = Clock(minutes=1, now=0.0)
        self.assertEqual(len(self.run_busy(c, 180)), 1)
        acts = c.tick([ob(running=True, state="idle")])
        self.assertEqual(acts, [("busy_since", "/p/a", None)])
        self.assertEqual(len(self.run_busy(c, 180)), 1)

    def test_busy_since_actions_and_mem(self):
        c = Clock(minutes=0)
        acts = c.tick(self.busy())
        self.assertEqual(acts, [("busy_since", "/p/a", c.now)])
        self.assertEqual(c.tick(self.busy()), [])
        self.assertEqual(cm.dump_watch(c.mem, c.now)["busy_since"], {"/p/a": c.mem.busy["/p/a"]["since"]})

    def test_disabled_with_zero(self):
        c = Clock(minutes=0)
        self.assertEqual(self.run_busy(c, 6 * 3600, step=3600), [])

    def test_copy_mode_never_alerts(self):
        c = Clock(minutes=1)
        for _ in range(10):
            self.assertEqual(notes(c.tick([ob(running=True, state="busy", in_copy_mode=True)])), [])
        self.assertNotIn("/p/a", c.mem.busy)

    def test_blocked_draft_unknown_keep_entry_same_turn(self):
        c = Clock(minutes=2, now=0.0)
        c.tick(self.busy())
        for st in ("blocked", "draft", "unknown", None):
            c.tick([ob(running=True, state=st)])
            self.assertIn("/p/a", c.mem.busy, st)
        self.assertEqual(len(notes(c.tick(self.busy(), dt=60))), 1)  # same turn: since never reset
        c.tick([ob(running=True, state="draft")])
        self.assertEqual(notes(c.tick(self.busy())), [])  # alerted once; blocked/draft did not re-arm

    def test_blocked_does_not_itself_alert(self):
        c = Clock(minutes=1)
        c.tick(self.busy())
        self.assertEqual(notes(c.tick([ob(running=True, state="blocked")], dt=600)), [])

    def test_session_gone_deletes(self):
        c = Clock()
        c.tick(self.busy())
        c.tick([ob(rc=None)])
        self.assertNotIn("/p/a", c.mem.busy)

    def test_paused_sessions_still_tracked(self):
        c = Clock(minutes=1, now=0.0)
        c.tick(self.busy(paused=True))
        self.assertEqual(len(notes(c.tick(self.busy(paused=True), dt=120))), 1)

    def test_decide_false_still_tracks_busy(self):
        c = Clock(minutes=1, now=0.0)
        c.tick(self.busy(), decide=False)
        self.assertEqual(len(notes(c.tick(self.busy(), decide=False, dt=120))), 1)
        self.assertEqual(c.mem.tick, 0)

    def test_busy_since_restored_after_restart(self):
        c = Clock()
        c.tick(self.busy())
        since = c.mem.busy["/p/a"]["since"]
        c2 = Clock(mem=cm.load_watch_mem(cm.dump_watch(c.mem, c.now)), now=c.now)
        c2.tick(self.busy())
        self.assertEqual(c2.mem.busy["/p/a"]["since"], since)


class TestWatchPersistence(Base):
    def test_roundtrip_and_garbage(self):
        m = cm.WatchMem()
        m.attempts = {"/p/a": [1.0, 2.0]}
        m.notified_exit = {"/p/a": 5.5}
        m.busy = {"/p/b": {"since": 9.0, "alerted": True}}
        m.breaker_until = 77.0
        d = cm.dump_watch(m, 123.0)
        self.assertEqual(d, {"updated": 123.0, "busy_since": {"/p/b": 9.0}, "attempts": {"/p/a": [1.0, 2.0]},
                             "notified_exit": {"/p/a": 5.5}, "breaker_until": 77.0})
        m2 = cm.load_watch_mem(d)
        self.assertEqual((m2.attempts, m2.notified_exit, m2.breaker_until), (m.attempts, m.notified_exit, 77.0))
        bad = cm.load_watch_mem({"attempts": {"x": "no", "y": [1, "z", True]}, "notified_exit": {"q": "s"},
                                 "busy_since": {"b": None}, "breaker_until": "soon"})
        self.assertEqual((bad.attempts, bad.notified_exit, bad.busy, bad.breaker_until), ({"y": [1.0]}, {}, {}, 0.0))
        self.assertEqual(cm.load_watch_mem(None).attempts, {})

    def test_atomic_write_leaves_old_file_on_failure(self):
        cm.write_watch(cm.WatchMem(), 1.0)
        f = self.chan / "watch.json"
        self.assertEqual(json.loads(f.read_text())["updated"], 1.0)
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(cm.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                cm.write_watch(cm.WatchMem(), 2.0)
        self.assertEqual(json.loads(f.read_text())["updated"], 1.0)  # untouched
        self.assertEqual([n for n in os.listdir(self.chan) if n.startswith("watch.json.")], [])  # no tmp litter
        cm.write_watch(cm.WatchMem(), 3.0)
        self.assertEqual(cm.read_watch()["updated"], 3.0)


# ---------------------------------------------------------------- watcher I/O
class WatcherBase(Base):
    def setUp(self):
        super().setUp()
        cm._settings_logged.clear()
        self.obs, self.sent, self.runs, self.send_ok = [], [], [], True
        self.run_result = (True, "recovered: ready\n")
        self.patch(cm, "observe_sessions", lambda: list(self.obs))
        self.patch(cm, "run_self", self.fake_run)
        self.patch(cm, "find_running", lambda p: None)
        self.clock = [100_000.0]
        self.mono = [1000.0]
        self.sync = cm.SyncClock(mono=lambda: self.mono[0])
        self.sync.ok()
        self.w = cm.Watcher(self.send, 60.0, self.sync, clock=lambda: self.clock[0])
        self.err = io.StringIO()
        p = mock.patch.object(sys, "stderr", self.err)
        p.start()
        self.addCleanup(p.stop)

    def fake_run(self, argv, timeout="auto"):
        self.runs.append((argv, timeout))
        return self.run_result

    def send(self, lines):
        if self.send_ok:
            self.sent.append(list(lines))
        return self.send_ok

    def settings(self, **kw):
        (self.chan / "daemon-settings.json").write_text(json.dumps(kw))

    def tick(self, dt=60.0):
        self.clock[0] += dt
        self.mono[0] += dt
        self.sync.ok() if self.sync_ok else None
        self.w.tick()

    sync_ok = True


class TestWatcherTick(WatcherBase):
    def test_recovery_only_via_recover_subcommand_with_timeout(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.tick()
        self.assertEqual(self.runs, [])
        self.tick()
        self.assertEqual(self.runs, [(["_recover", "/p/a"], 300)])
        self.assertEqual(self.sent, [["a crashed (exit 137); auto-recovered"]])
        self.assertEqual(len(self.w.mem.attempts["/p/a"]), 1)

    def test_default_off_and_kill_switch(self):
        self.obs = [ob(rc=137)]  # no settings file at all
        for _ in range(4):
            self.tick()
        self.assertEqual((self.runs, self.sent), ([], []))
        self.settings(auto_recover=True)
        self.tick()
        self.assertEqual(len(self.runs), 1)  # live reload; debounce already satisfied
        self.settings(auto_recover=False)  # kill switch
        self.obs = [ob("/p/b", rc=137)]
        self.tick()
        self.tick()
        self.assertEqual(len(self.runs), 1)

    def test_unparsable_settings_fail_closed_then_resume(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.tick()
        (self.chan / "daemon-settings.json").write_text("{nope")
        self.tick()  # invalid file while running: auto_recover forced off, no recovery
        self.tick()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(self.err.getvalue().count("daemon-settings.json"), 1)  # logged once
        self.settings(auto_recover=True)  # fixed: resumes
        self.tick()
        self.assertEqual(len(self.runs), 1)
        (self.chan / "daemon-settings.json").write_text("{nope")
        # fresh watcher (daemon start) with an invalid file: off
        w2 = cm.Watcher(self.send, 60.0, self.sync, clock=lambda: self.clock[0])
        self.obs = [ob("/p/z", rc=137)]
        for _ in range(3):
            self.clock[0] += 60
            self.sync.ok()
            w2.tick()
        self.assertEqual(len(self.runs), 1)  # nothing new
        self.assertFalse(w2.settings["auto_recover"])

    def test_lock_held_elsewhere_skips_decisions_but_observes_and_writes_watch(self):
        self.settings(auto_recover=True, busy_alert_minutes=0)
        self.obs = [ob(rc=137), ob("/p/b", running=True, state="busy")]
        self.tick()
        self.tick()
        self.runs.clear()
        self.w.mem.first_down.clear()
        with open(self.chan / "lifecycle.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            for _ in range(3):
                self.tick()
            self.assertEqual(self.runs, [])
            self.assertIn("lifecycle busy, skipping tick", self.err.getvalue())
            watch = cm.read_watch()
            self.assertEqual(watch["updated"], self.clock[0])
            self.assertIn("/p/b", watch["busy_since"])
        self.assertEqual(self.w.mem.first_down, {})  # skipped ticks did not count towards the debounce
        self.tick()
        self.tick()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.runs[0][1], 300)

    def test_lock_released_before_recover_runs(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        depth = []
        self.patch(cm, "run_self", lambda argv, timeout="auto": depth.append(cm._depth()) or (True, "recovered: ready"))
        self.tick()
        self.tick()
        self.assertEqual(depth, [0])  # the watcher must NOT hold the lock while _recover takes it

    def test_set_attention_written_to_registry(self):
        self.settings(auto_recover=True)
        cm.register(Path("/p/a"), "0", [])
        self.obs = [ob(rc=137)]
        self.w.mem.attempts["/p/a"] = [self.clock[0]] * 3
        self.tick()
        self.tick()
        self.assertTrue(cm.load_registry()["/p/a"]["attention"].startswith("crash loop"))
        self.assertEqual(self.runs, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("giving up on a", self.sent[0][0])

    def test_recover_failure_and_skipped(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.run_result = (False, "claude-matrix: boom\nfailed: boom\n")
        self.tick()
        self.tick()
        self.assertEqual(self.sent, [["auto-recover of a failed (1/3): boom"]])
        self.run_result = (True, "skipped: running\n")
        self.tick()
        self.assertEqual(len(self.sent), 1)  # no notice for a skip
        self.assertEqual(len(self.w.mem.attempts["/p/a"]), 1)  # and the attempt was refunded

    def test_recover_failing_during_homeserver_outage_refunds_attempt(self):
        """Found live (V7.8): the sync went stale mid-recovery (launcher could not join the room): no failure,
        no counted attempt, no give-up."""
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]

        def fail_after_outage(argv, timeout="auto"):
            self.mono[0] += 500  # /sync has been failing for ages by the time the launcher gave up
            return False, "claude-matrix: POST /join failed\nfailed: POST /join failed\n"

        self.patch(cm, "run_self", fail_after_outage)
        self.tick()
        self.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.w.mem.attempts["/p/a"], [])

    def test_recover_timeout_alive(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.run_result = (True, "warn\nrecovered: timeout\n")
        self.patch(cm, "find_running", lambda p: 123)
        self.tick()
        self.tick()
        self.assertEqual(self.sent, [["a crashed (exit 137); auto-recovered (slow to start)"]])

    def test_recover_exception_is_contained(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.patch(cm, "run_self", mock.Mock(side_effect=RuntimeError("x")))
        self.tick()
        self.tick()
        self.assertIn("action recover failed", self.err.getvalue())

    def test_watch_json_written_every_tick_including_off(self):
        self.obs = [ob("/p/b", running=True, state="busy")]
        self.tick()
        self.assertIn("/p/b", cm.read_watch()["busy_since"])
        self.obs = [ob("/p/b", running=True, state="idle")]
        self.tick()
        self.assertEqual(cm.read_watch()["busy_since"], {})

    def test_attempts_persist_across_watcher_restart(self):
        self.settings(auto_recover=True)
        self.obs = [ob(rc=137)]
        self.tick()
        self.tick()
        w2 = cm.Watcher(self.send, 60.0, self.sync, clock=lambda: self.clock[0])
        self.assertEqual(w2.mem.attempts, self.w.mem.attempts)
        self.assertEqual(len(w2.mem.attempts["/p/a"]), 1)

    def test_busy_alert_combined_with_other_notices(self):
        self.settings(busy_alert_minutes=1)
        self.obs = [ob(running=True, state="busy"), ob("/p/b", rc=0)]
        self.tick()
        self.tick()
        self.assertEqual(len(self.sent), 1)  # one combined notice
        self.assertEqual(len(self.sent[0]), 2)
        self.assertTrue(any("busy for" in l for l in self.sent[0]))
        self.assertTrue(any("b exited (code 0)" in l for l in self.sent[0]))


class TestOutbox(WatcherBase):
    def test_undelivered_kept_and_reposted_verbatim(self):
        self.obs = [ob(rc=0)]
        self.send_ok = False
        self.tick()
        self.tick()
        self.assertEqual(len(self.w.mem.outbox), 1)
        self.tick()
        self.assertEqual(len(self.w.mem.outbox), 1)  # not duplicated while down
        self.send_ok = True
        self.obs = []
        self.tick()
        self.assertEqual(self.sent, [["a exited (code 0); not auto-recovering. NOTE the next daemon "
                                      "restart's startup_up will start it unless you !pause a or !stop a"]])
        self.assertEqual(self.w.mem.outbox, [])

    def test_unhealthy_sync_defers_posting(self):
        self.sync_ok = False
        self.sync.last = None  # /sync has never succeeded
        self.obs = [ob(rc=0)]
        for _ in range(4):
            self.tick(dt=60)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.w.mem.outbox), 1)
        self.sync_ok = True
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.w.mem.outbox, [])

    def test_give_up_notice_not_lost(self):
        self.settings(auto_recover=True)
        cm.register(Path("/p/a"), "0", [])
        self.obs = [ob(rc=137)]
        self.w.mem.attempts["/p/a"] = [self.clock[0]] * 3
        self.send_ok = False
        self.tick()
        self.tick()  # gave up here; post failed
        self.assertEqual(len(self.w.mem.outbox), 1)
        self.assertIn("giving up on a", self.w.mem.outbox[0])
        self.obs = [ob(rc=137, attention=True)]
        for _ in range(3):
            self.tick()
        self.send_ok = True
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("giving up on a", self.sent[0][0])

    def test_new_and_backlog_combine_into_one_post(self):
        self.send_ok = False
        self.w.deliver(["one"], True)
        self.send_ok = True
        self.assertTrue(self.w.deliver(["two", "three"], True))
        self.assertEqual(self.sent, [["one", "two", "three"]])
        self.assertFalse(self.w.deliver([], True))  # nothing to post
        self.assertEqual(len(self.sent), 1)

    def test_outbox_bounded(self):
        self.send_ok = False
        self.w.deliver([f"n{i}" for i in range(cm.OUTBOX_MAX + 10)], True)
        self.assertEqual(len(self.w.mem.outbox), cm.OUTBOX_MAX)
        self.assertEqual(self.w.mem.outbox[-1], f"n{cm.OUTBOX_MAX + 9}")

    def test_plain_notice_format(self):
        n = cm.plain_notice(["a crashed (exit 137); auto-recovered", "b busy for 47m00s (!tail b)"])
        self.assertEqual(n["msgtype"], "m.notice")
        self.assertEqual(n["body"], "a crashed (exit 137); auto-recovered\nb busy for 47m00s (!tail b)")
        self.assertNotIn("formatted_body", n)  # no code block
        self.assertNotIn("<", json.dumps(n))
        self.assertTrue(n["body"].isascii())  # no emoji
        self.assertLessEqual(len(cm.plain_notice(["x" * 5000])["body"]), cm.MAX_REPLY + 20)

    def test_post_returns_bool_used_by_send(self):
        class MX:
            bot = "@b:s"

            def __init__(s, ret):
                s.ret = ret

            def q(s, x):
                return x

            def call(s, *a, **k):
                return s.ret
        self.assertTrue(cm.post(MX({}), "!r:s", cm.plain_notice(["x"])))
        self.assertFalse(cm.post(MX(None), "!r:s", cm.plain_notice(["x"])))


class TestSyncClock(unittest.TestCase):
    def test_health_window(self):
        t = [0.0]
        s = cm.SyncClock(mono=lambda: t[0])
        self.assertFalse(s.healthy(60))  # never synced
        s.ok()
        t[0] = 30 + 2 * 60 - 0.1
        self.assertTrue(s.healthy(60))
        t[0] = 30 + 2 * 60
        self.assertFalse(s.healthy(60))
        self.assertTrue(cm.SyncClock(mono=lambda: 0.0) is not s)
        s.ok()
        self.assertTrue(s.healthy(60))

    def test_watch_interval(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_MATRIX_WATCH_INTERVAL", None)
            self.assertEqual(cm.watch_interval(), 60.0)
            for v, want in (("4", 4.0), ("0.5", 0.5), ("x", 60.0), ("0", 60.0), ("-3", 60.0)):
                os.environ["CLAUDE_MATRIX_WATCH_INTERVAL"] = v
                self.assertEqual(cm.watch_interval(), want, v)


class TestWatcherThreadGating(Base):
    def test_no_tick_before_startup_done(self):
        ticks, ev, stop = [], threading.Event(), threading.Event()

        class W:
            def tick(s):
                ticks.append(1)
        t = threading.Thread(target=cm.watcher, args=(W(), ev, 0.01, stop), daemon=True)
        t.start()
        time.sleep(0.2)
        self.assertEqual(ticks, [])
        ev.set()
        deadline = time.monotonic() + 3
        while not ticks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ticks)
        stop.set()
        t.join(3)
        self.assertFalse(t.is_alive())

    def test_tick_exception_does_not_kill_thread(self):
        n, stop, ev = [], threading.Event(), threading.Event()
        ev.set()

        class W:
            def tick(s):
                n.append(1)
                if len(n) == 1:
                    raise RuntimeError("x")
                stop.set()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            cm.watcher(W(), ev, 0.01, stop)
        self.assertEqual(len(n), 2)

    def test_startup_job_sets_event_even_on_failure(self):
        ev = threading.Event()
        self.patch(cm, "startup_up", mock.Mock(side_effect=RuntimeError("x")))
        with self.assertRaises(RuntimeError):
            cm.startup_job(None, "!r", ev)()
        self.assertTrue(ev.is_set())
        ev2, called = threading.Event(), []
        self.patch(cm, "startup_up", lambda mx, r: called.append(ev2.is_set()))
        cm.startup_job(None, "!r", ev2)()
        self.assertEqual(called, [False])  # set only AFTER startup_up finished
        self.assertTrue(ev2.is_set())

    def test_daemon_wiring(self):
        """daemon(): watcher thread is started after the first sync; startup_done is set by the startup job;
        every good /sync marks the clock."""
        for name, val in {"check_scope": lambda: None, "daemon_lock": lambda: None, "load_env": lambda: {},
                          "load_owners": lambda: ["@u:s"], "ensure_control_room": lambda *a: "!c:s",
                          "post": lambda *a: True}.items():
            self.patch(cm, name, val)
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "Matrix", lambda env: FakeMx())
        started, order = {}, []
        startup_ran = threading.Event()
        self.patch(cm, "startup_up", lambda mx, r: (order.append("startup"), startup_ran.set()))
        self.patch(cm, "watcher", lambda w, ev, interval, stop=None: started.update(w=w, ev=ev, interval=interval,
                                                                                   startup_before=startup_ran.is_set()))
        calls = []

        def sync_once(mx, room, since, timeout):
            calls.append(since)
            if len(calls) == 1:
                return {"next_batch": "s1"}
            if len(calls) == 2:
                started["clock_at_second_sync"] = started["w"].sync.last
                return {"next_batch": "s2"}
            raise RuntimeError("stop loop")
        self.patch(cm, "sync_once", sync_once)
        self.patch(cm.time, "sleep", lambda s: None)
        with self.assertRaises(RuntimeError), contextlib.redirect_stderr(io.StringIO()):
            cm.daemon([])
        deadline = time.monotonic() + 3
        while "w" not in started and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(startup_ran.wait(3))
        self.assertTrue(started["ev"].wait(3))
        self.assertIsInstance(started["w"], cm.Watcher)
        self.assertIsNotNone(started["w"].sync.last)  # marked by the initial sync
        self.assertEqual(started["interval"], 60.0)
        self.assertEqual(calls, [None, "s1", "s2"])


class TestObserve(Base):
    def test_window_marks(self):
        out = "0\tclaude-a\t1\t1\n0\talpha\t1\t\n0\tzsh\t\t\n0\tdup\t1\t\n0\tdup\t1\t1\ncmtest\tother\t1\t1\n"
        self.tmux.handlers["list-panes"] = CP(out)
        self.assertEqual(cm.window_marks(), {"claude-a": True, "alpha": False, "dup": True, "other": True})
        self.assertIn("#{@claude-matrix-exitfile}", self.tmux.calls[-1][3])
        self.patch(cm, "scope_session", lambda: "cmtest")
        self.assertEqual(cm.window_marks(), {"other": True})
        self.tmux.handlers["list-panes"] = CP("", 1)
        self.assertEqual(cm.window_marks(), {})

    def test_observe_sessions(self):
        pa, pb, pc = self.tmp / "alpha", self.tmp / "beta", self.tmp / "gamma"
        for p in (pa, pb, pc):
            p.mkdir()
        cm.register(pa, "0", [])
        cm.register(pb, "0", [])
        cm.register(pc, "0", [])
        cm.update_registry(pc, paused=True, attention="loop")
        self.mkproc(100, 1)
        self.session_proc(300, 100, pa)
        (self.chan / "exit").mkdir()
        cm.exit_file(pb).write_text("137\n")
        cm.exit_file(pa).write_text("1\n")  # stale file of a RUNNING session is not consulted
        os.utime(cm.exit_file(pa), (time.time() - 500,) * 2)
        self.patch(cm, "proc_start_time", lambda pid: time.time() - 10)  # it started after the file was written

        def list_panes(a):
            if "pane_pid" in a[3]:
                return CP("100 %1 0:alpha\n")
            return CP("0\talpha\t1\t1\n0\tbeta\t1\t\n")
        self.tmux.handlers["list-panes"] = list_panes
        self.tmux.handlers["display-message"] = CP("0\n")
        self.tmux.handlers["capture-pane"] = CP(screen(""))
        obs = {o.name: o for o in cm.observe_sessions()}
        self.assertEqual(set(obs), {"alpha", "beta", "gamma"})
        a, b, c = obs["alpha"], obs["beta"], obs["gamma"]
        self.assertEqual((a.running, a.state, a.in_copy_mode, a.exit_rc, a.wrapped), (True, "idle", False, None, True))
        self.assertEqual((b.running, b.state, b.exit_rc, b.wrapped), (False, None, 137, False))
        self.assertTrue(b.exit_mtime)
        self.assertEqual((c.paused, c.attention), (True, True))
        self.tmux.handlers["display-message"] = CP("1\n")  # copy-mode
        self.assertTrue({o.name: o for o in cm.observe_sessions()}["alpha"].in_copy_mode)


# ---------------------------------------------------------------- _recover
class TestRecoverCmd(Base):
    def setUp(self):
        super().setUp()
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        cm.register(self.proj, "0", ["--model", "opus"])
        (self.chan / "exit").mkdir()
        cm.exit_file(self.proj).write_text("137\n")
        self.spawned = []
        self.depth = []

        def fake_spawn(project, **kw):
            self.depth.append(cm._depth())
            self.spawned.append((project, kw))
            print("claude-matrix: spawned x (room y)")
            print("claude-matrix: warning: noisy stderr", file=sys.stderr)
            return self.outcome
        self.outcome = "ready"
        self.patch(cm, "do_spawn", fake_spawn)
        self.patch(cm, "find_running", lambda p: None)
        orig = cm.lifecycle_lock
        self.patch(cm, "lifecycle_lock", lambda wait=None: orig(wait=0.1 if wait else wait))

    def run_cmd(self, path=None):
        return run_out(cm.cmd_recover, [str(path or self.proj)])

    def last(self, out):
        return out.strip().splitlines()[-1]

    def test_happy_path(self):
        out, err, code = self.run_cmd()
        self.assertEqual((self.last(out), code, err), ("recovered: ready", None, ""))
        self.assertEqual(self.spawned[0][1], {"tmux_session": "0", "extra": ["--model", "opus"], "cont": True,
                                              "clear_attention": False})
        self.assertEqual(self.depth, [1])  # spawned INSIDE the lifecycle lock
        self.assertIn("noisy stderr", out)  # merged in order, result still last

    def test_outcomes_passed_through(self):
        for o in ("trust", "timeout"):
            self.outcome = o
            self.assertEqual(self.last(self.run_cmd()[0]), f"recovered: {o}")

    def test_skips(self):
        cases = {
            "not registered": lambda: cm.unregister(self.proj),
            "paused": lambda: cm.update_registry(self.proj, paused=True),
            "needs attention": lambda: cm.update_registry(self.proj, attention="loop"),
            "already running": lambda: self.patch(cm, "find_running", lambda p: 42),
            "exit code not a known crash": lambda: cm.exit_file(self.proj).write_text("0\n"),
        }
        for why, mutate in cases.items():
            self.setUp()
            mutate()
            out, err, code = self.run_cmd()
            self.assertEqual((self.last(out), code), (f"skipped: {why}", None), why)
            self.assertEqual(self.spawned, [], why)
        for txt in ("129\n", "130\n", "junk"):
            self.setUp()
            cm.exit_file(self.proj).write_text(txt)
            self.assertEqual(self.last(self.run_cmd()[0]), "skipped: exit code not a known crash", txt)
        self.setUp()
        cm.exit_file(self.proj).unlink()
        self.assertEqual(self.last(self.run_cmd()[0]), "skipped: exit code not a known crash")
        self.assertEqual(self.spawned, [])

    def test_lock_held_by_another_process(self):
        with open(self.chan / "lifecycle.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            t0 = time.monotonic()
            out, err, code = self.run_cmd()
        self.assertEqual((self.last(out), code), ("skipped: lifecycle busy", None))
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(self.spawned, [])

    def test_race_state_changes_between_decision_and_lock(self):
        """The watcher decided before the lock; everything is re-validated inside it."""
        real_lock = cm.lifecycle_lock

        @contextlib.contextmanager
        def racing(wait=None):
            with real_lock(wait) as got:
                cm.update_registry(self.proj, paused=True)  # user paused it while we waited for the lock
                yield got
        self.patch(cm, "lifecycle_lock", racing)
        self.assertEqual(self.last(self.run_cmd()[0]), "skipped: paused")
        self.assertEqual(self.spawned, [])

    def test_spawn_failure_last_line_and_rc(self):
        def boom(project, **kw):
            print("claude-matrix: tmux new-window failed: no server", file=sys.stderr)
            raise SystemExit(1)
        self.patch(cm, "do_spawn", boom)
        out, err, code = self.run_cmd()
        self.assertEqual(code, 1)
        self.assertEqual(self.last(out), "failed: tmux new-window failed: no server")

    def test_usage_and_path_checks(self):
        for argv in ([], ["rel/path"], ["/a", "/b"]):
            out, err, code = run_out(cm.cmd_recover, argv)
            self.assertEqual(code, 1, argv)
        out, err, code = run_out(cm.cmd_recover, ["/etc"])  # arbitrary path: not registered => refused
        self.assertEqual(self.last(out), "skipped: not registered")
        self.assertEqual(self.spawned, [])

    def test_does_not_clear_attention_with_real_do_spawn(self):
        self.patch(cm, "do_spawn", ORIG_DO_SPAWN)
        cm.update_registry(self.proj, paused=None)
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "pick_tmux_session", lambda s: "0")
        self.patch(cm, "cleanup_stale_windows", lambda p: None)
        self.patch(cm, "launch_window", lambda *a, **k: ("@1", "%1", "0:x"))
        self.patch(cm, "wait_ready", lambda *a: "ready")
        self.assertEqual(self.last(self.run_cmd()[0]), "recovered: ready")
        self.assertNotIn("attention", cm.load_registry()[str(self.proj)])  # none was set
        cm.update_registry(self.proj, attention="x")
        self.assertEqual(self.last(self.run_cmd()[0]), "skipped: needs attention")  # refuses flagged sessions

    def test_registered_in_commands_but_not_lifecycle(self):
        self.assertIs(cm.COMMANDS["_recover"], cm.cmd_recover)
        self.assertNotIn("_recover", cm.LIFECYCLE_CMDS)
        self.assertEqual(cm.command_argv("_recover", ["a"]), "unknown command !_recover (try !help)")


ORIG_DO_SPAWN = cm.do_spawn


class TestCliQuiet(Base):
    """Nothing in the watcher machinery may leak into a CLI's stdout (status and friends stay clean)."""

    def test_status_does_not_run_watcher_code(self):
        called = []
        self.patch(cm, "observe_sessions", lambda: called.append(1) or [])
        self.patch(cm, "write_watch", lambda *a: called.append(2))
        cm.register(self.tmp, "0", [])
        out, err, code = run_out(cm.cmd_status, [])
        self.assertEqual(called, [])
        self.assertNotIn("recover", out + err)

    def test_help_documents_auto_recover(self):
        self.assertIn("auto_recover", cm.HELP)
        self.assertLessEqual(len(cm.HELP), cm.MAX_REPLY)


# ================================================================ pre-release review fixes
class TestReviewExitFile(Base):
    def test_exit_file_older_than_running_process_ignored(self):
        p = self.tmp / "proj"
        p.mkdir()
        (self.chan / "exit").mkdir()
        self.mkproc(100, 1)
        self.session_proc(300, 100, p)
        f = cm.exit_file(p)
        f.write_text("137\n")
        now = time.time()
        self.fake_start(300, now)
        os.utime(f, (now - 100, now - 100))  # written before the running process started: stale
        self.assertIsNone(cm.read_exit_code(p))
        self.assertIsNone(cm.read_exit_code(p, 300))
        self.assertEqual(cm.read_exit_code(p, None)[0], 137)  # explicitly "not running": consulted
        os.utime(f, (now + 5, now + 5))  # written after the process started: its own
        self.assertEqual(cm.read_exit_code(p)[0], 137)

    def fake_start(self, pid, wall, clk=100):
        """Give pid a /proc/<pid>/stat whose start time converts to `wall` (btime 1000 + ticks/clk)."""
        self.patch(cm.os, "sysconf", lambda name: clk)
        (cm.PROC / "stat").write_text(f"cpu 1 2 3\nbtime 1000\n")
        f = ["0"] * 30
        f[17] = str(int((wall - 1000) * clk))  # field 22 overall = index 19 after "(comm)"; "S ppid" precede f
        (cm.PROC / str(pid) / "stat").write_text(f"{pid} (a b) S 1 " + " ".join(f))

    def test_proc_start_time_conversion(self):
        self.mkproc(300, 1)
        self.fake_start(300, 1234.5)
        self.assertAlmostEqual(cm.proc_start_time(300), 1234.5)
        self.assertIsNone(cm.proc_start_time(999))  # no such pid
        (cm.PROC / "stat").write_text("cpu 1\n")  # no btime
        self.assertIsNone(cm.proc_start_time(300))
        (cm.PROC / "300" / "stat").write_bytes(b"300 (a\xff b) S 1 0")  # short/garbled
        (cm.PROC / "stat").write_text("btime 1000\n")
        self.assertIsNone(cm.proc_start_time(300))

    def test_observe_running_ignores_stale_exit_file(self):
        p = self.tmp / "proj"
        p.mkdir()
        (self.chan / "exit").mkdir()
        cm.register(p, "0", [])
        self.mkproc(100, 1)
        self.session_proc(300, 100, p)
        self.fake_start(300, time.time())
        cm.exit_file(p).write_text("137\n")
        os.utime(cm.exit_file(p), (time.time() - 500,) * 2)
        self.patch(cm, "pane_map", lambda: {})
        self.patch(cm, "window_marks", lambda: {})
        self.patch(cm, "session_pane", lambda pid, panes=None: None)
        o = cm.observe_sessions()[0]
        self.assertTrue(o.running)
        self.assertIsNone(o.exit_rc)

    def test_recover_revalidation_uses_process_start(self):
        p = self.tmp / "proj"
        p.mkdir()
        (self.chan / "exit").mkdir()
        self.mkproc(100, 1)
        self.session_proc(300, 100, p)
        self.fake_start(300, time.time())
        cm.exit_file(p).write_text("137\n")
        os.utime(cm.exit_file(p), (time.time() - 500,) * 2)
        self.assertIsNone(cm.read_exit_code(p))  # pid looked up: stale vs the running process

    def test_crash_then_hand_start_then_exit_never_recovers(self):
        p = self.tmp / "proj"
        p.mkdir()
        (self.chan / "exit").mkdir()
        cm.exit_file(p).write_text("137\n")  # the crash (auto_recover was off)
        self.assertEqual(cm.read_exit_code(p, None)[0], 137)
        order = []
        exit_state = []
        orig_clear = cm.clear_exit_file
        self.patch(cm, "clear_exit_file", lambda proj: order.append("clear") or orig_clear(proj))

        class FM:
            bot = "@b:s"

            def __init__(s, env):
                order.append("Matrix()")

            def space(s, env):
                order.append("space")
                exit_state.append(cm.exit_file(p).exists())
                return None

            def resolve(s, r):
                return r

            def join(s, r):
                order.append("join")
                exit_state.append(cm.exit_file(p).exists())

            def prepare_room(s, *a):
                order.append("prepare")

            def create(s, *a):
                order.append("create")
                return "!new:s"
        self.patch(cm, "load_env", lambda: order.append("load_env") or {})
        self.patch(cm, "Matrix", FM)
        self.patch(cm, "load_owners", lambda: ["@u:s"])
        self.patch(cm, "project_dir", lambda cwd=None: p)
        self.patch(cm, "load_rooms", lambda: {str(p): {"room_id": "!old:s"}})
        self.patch(cm, "save_rooms", lambda r: None)
        self.patch(cm.os, "execvpe", lambda f, cmd, env: None)
        self.patch(cm, "PLUGIN_DIR", SCRIPT.parent.parent / "plugins/matrix-channel")
        self.patch(sys, "argv", ["cm"])
        cm.main()
        self.assertEqual(order[0], "clear")  # before load_env / any Matrix call
        self.assertTrue(exit_state and not any(exit_state))  # gone at the first Matrix call and at join
        self.assertFalse(cm.exit_file(p).exists())
        c = Clock(auto=True)  # user later enabled auto_recover, then closed the session with /exit
        ex = cm.read_exit_code(p, None)
        self.assertIsNone(ex)
        for _ in range(4):
            acts = c.tick([ob(key=str(p), rc=ex[0] if ex else None)])
            self.assertNotIn("recover", kinds(acts))


class TestNonUtf8State(Base):
    BAD = b'{"a": "\xff"}'

    def test_settings(self):
        cm._settings_logged.clear()
        (self.chan / "daemon-settings.json").write_bytes(b'{"auto_recover": true, "x": "\xff"}')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(cm.load_settings(None)["auto_recover"])
            good = {"auto_recover": True, "busy_alert_minutes": 7.0}
            self.assertEqual(cm.load_settings(good), {"auto_recover": False, "busy_alert_minutes": 7.0})

    def test_spawn_roots_refuse(self):
        (self.chan / "daemon-settings.json").write_bytes(self.BAD)
        self.assertEqual(cm.spawn_roots(), [])

    def test_json_state_files(self):
        for name, fn in (("rooms.json", cm.load_rooms), ("registry.json", cm.load_registry)):
            (self.chan / name).write_bytes(self.BAD)
            self.assertEqual(fn(), {})
        (self.chan / "watch.json").write_bytes(self.BAD)
        self.assertIsNone(cm.read_watch())
        self.assertEqual(cm.load_watch_mem().attempts, {})

    def test_control_file_refuses_cleanly(self):
        cm.CONTROL_FILE.write_bytes(self.BAD)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cm.ensure_control_room(FakeMx(), {}, ["@u:s"])

    def test_exit_file(self):
        (self.chan / "exit").mkdir()
        p = self.tmp / "proj"
        cm.exit_file(p).write_bytes(b"1\xff\n")
        self.assertIsNone(cm.read_exit_code(p, None))

    def test_env_and_owners_and_proc(self):
        (self.chan / ".env").write_bytes(b"MATRIX_ACCESS_TOKEN=abcdefghij\n# \xff\n")
        self.assertEqual(cm._env_token(), "abcdefghij")
        (self.chan / "access.json").write_bytes(self.BAD)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cm.load_owners()
        self.mkproc(7, 1)
        (cm.PROC / "7" / "stat").write_bytes(b"7 (a\xff) S 1 0")
        self.assertEqual(cm.proc_ppid(7), 1)
        self.assertTrue(cm.proc_alive(7))

    def test_watcher_tick_survives(self):
        for name in ("daemon-settings.json", "registry.json", "watch.json", "rooms.json"):
            (self.chan / name).write_bytes(self.BAD)
        w = cm.Watcher(lambda lines: True, 60.0, cm.SyncClock(), mem=cm.WatchMem())
        self.patch(cm, "pane_map", lambda: {})
        self.patch(cm, "window_marks", lambda: {})
        with contextlib.redirect_stderr(io.StringIO()):
            w.tick()
            w.tick()


class TestGracefulExitGate(Base):
    def setUp(self):
        super().setUp()
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%9", "0:w"))
        self.patch(cm.time, "sleep", lambda s: None)
        self.patch(cm, "cleanup_window", lambda pane: None)
        self.alive = [True]
        self.patch(cm, "proc_alive", lambda pid: self.alive.pop(0) if self.alive else False)
        self.caps = []
        self.patch(cm, "capture_pane", lambda pane, history=0, ansi=True: self.caps.pop(0) if self.caps else None)
        self.states = ["idle"]
        self.patch(cm, "classify", lambda pane: self.states.pop(0))

    def keys(self):
        return [c[-1] for c in self.tmux.sent()]

    def test_ok_path_presses_enter_after_verifying_box(self):
        self.caps = [(False, screen("/exit"))]
        self.alive = [True, False]
        self.assertEqual(cm.graceful_exit(5), "ok")
        self.assertEqual(self.keys(), ["/exit", "Enter"])

    def test_busy_after_typing_never_enters(self):
        # the turn started between classify and typing: spinner/footer now visible
        self.caps = [(False, screen("/exit", extra="\nesc to interrupt")), (False, screen("", extra="\nesc to interrupt"))]
        self.assertEqual(cm.graceful_exit(5), "busy")
        self.assertNotIn("Enter", self.keys())
        self.assertIn("C-u", self.keys())

    def test_live_spinner_without_footer_never_enters(self):
        fx = (FIXTURES / "busy-main-with-agent-row.ansi.txt").read_text()
        self.caps = [(False, fx), (False, fx)]
        self.assertEqual(cm.graceful_exit(5), "busy")
        self.assertNotIn("Enter", self.keys())

    def test_wrong_text_in_box_never_enters(self):
        self.caps = [(False, screen("/exitx")), (False, screen("/exitx"))]
        self.assertEqual(cm.graceful_exit(5), "draft")
        self.assertNotIn("Enter", self.keys())
        self.assertIn("C-u", self.keys())

    def test_cleared_box_is_uncertain_and_copy_mode_or_no_capture_never_enter(self):
        for caps, want in (([(False, screen("zzz")), (False, screen(""))], "uncertain"),
                           ([(True, screen("/exit")), (True, screen("/exit"))], "busy"),
                           ([None, None], "unknown")):
            self.tmux.calls.clear()
            self.caps = list(caps)
            self.states = ["idle"]
            self.assertEqual(cm.graceful_exit(5), want)
            self.assertNotIn("Enter", self.keys())


class TestSpinnerBusy(unittest.TestCase):
    C = staticmethod(cm.classify_text)

    def fixture_lines(self):
        return (FIXTURES / "busy-main-with-agent-row.ansi.txt").read_text().split("\n")

    def test_spinner_alone_is_busy(self):
        # real fixture minus footer hints and the agent rows: only the live spinner above the box remains
        lines = self.fixture_lines()
        i = next(k for k, l in enumerate(lines) if "Propagating" in l)
        top = lines[:i + 2]
        box = [l for l in lines[i + 2:] if "─" in l or "❯" in l or "➑" in l][:3]
        txt = "\n".join(top + box).replace(" · esc to interrupt", "")
        self.assertNotIn("esc to interrupt", txt)
        self.assertNotIn("to manage", txt)
        self.assertEqual(self.C(txt), "busy")

    def test_finished_turn_summary_stays_idle(self):
        self.assertEqual(self.C(screen("", mid="✻ Baked for 23s\n")), "idle")
        self.assertEqual(self.C(screen("", mid="✻ Baked for 1m 3s · ↓ 3.1k tokens\n")), "idle")

    def test_spinner_shape_and_lookback(self):
        live = "* Propagating… (27s · ↓ 3.1k tokens)\n"
        self.assertEqual(self.C(screen("", mid=live)), "busy")
        self.assertEqual(self.C(screen("", mid="✻ Thinking… (2m 5s)\n")), "busy")
        far = live + "x\n" * 30  # scrolled far above the box: not live any more
        self.assertEqual(self.C(screen("", mid=far)), "idle")
        self.assertEqual(self.C(screen("", mid="✻ Pondered for 5s\n")), "idle")


class TestAutoTrust(Base):
    TRUST_NO = "Quick safety check\n \u276f No, exit\n   Yes, I trust this folder\n enter to confirm"
    TRUST_YES = "Quick safety check\n   No, exit\n \u276f Yes, I trust this folder\n enter to confirm"
    NUM_NO = " \u276f 1. No, exit\n   2. Yes, I trust this folder"
    NUM_YES = "   1. No, exit\n \u276f 2. Yes, I trust this folder"
    READY = "Channels (experimental)"

    def setUp(self):
        super().setUp()
        self.clock = [0.0]

        def sleep(x):
            self.clock[0] += x
        self.patch(cm.time, "sleep", sleep)
        self.patch(cm.time, "monotonic", lambda: self.clock[0])
        self.keys = []

    def tmux_seq(self, screens):
        it = iter(screens)
        last = [screens[-1]]

        def fake(*a, check=True):
            if a[0] == "send-keys":
                self.keys.append(a[-1])
                return CP("")
            if a[0] == "capture-pane":
                try:
                    last[0] = next(it)
                except StopIteration:
                    pass
                return CP(last[0])
            return CP("")
        self.patch(cm, "tmux", fake)

    def run_wait(self, screens, auto_trust):
        self.tmux_seq(screens)
        return cm.wait_ready("%1", "l", Path("/x"), False, auto_trust)

    def test_trust_answered_when_allowed(self):
        # poll shows the prompt on No; answer: look (No) -> Down -> look (Yes) -> Enter; then the banner.
        out = self.run_wait([self.TRUST_NO, self.TRUST_NO, self.TRUST_YES, self.READY], True)
        self.assertEqual(out, "ready")
        self.assertEqual(self.keys, ["Down", "Enter"])

    def test_numbered_layout(self):
        out = self.run_wait([self.NUM_NO, self.NUM_NO, self.NUM_YES, self.READY], True)
        self.assertEqual(out, "ready")
        self.assertEqual(self.keys, ["Down", "Enter"])

    def test_menu_already_on_yes_gets_enter_only(self):
        out = self.run_wait([self.TRUST_YES, self.TRUST_YES, self.READY], True)
        self.assertEqual(out, "ready")
        self.assertEqual(self.keys, ["Enter"])  # a blind Down would move the cursor to "No, exit"

    def test_selection_never_lands_on_yes(self):
        out = self.run_wait([self.TRUST_NO, self.TRUST_NO, self.TRUST_NO], True)
        self.assertEqual(out, "trust")
        self.assertEqual(self.keys, ["Down"])  # no Enter: never confirm "No, exit"

    def test_broader_trust_options_are_refused(self):
        for variant in (
            " \u276f Yes, I trust this folder and its repository\n   No, exit",
            "This folder says it's in a worktree of: /x\n \u276f Yes, I trust this folder\n   No, exit",
            "Trust repo and home folder:\n \u276f Yes, I trust this folder\n   No, exit",
            "   No, exit\n \u276f Yes, I trust this folder\n   Yes, trust every listed worktree",
        ):
            self.keys.clear()
            self.assertEqual(self.run_wait([variant, variant], True), "trust", variant)
            self.assertEqual(self.keys, [], variant)

    def test_two_cursors_or_extra_options_refused(self):
        two = " \u276f No, exit\n \u276f Yes, I trust this folder"
        self.assertEqual(self.run_wait([two, two], True), "trust")
        extra = " \u276f Yes, I trust this folder\n   No, exit\n   Maybe later"
        self.assertIsNotNone(cm.trust_menu(extra))  # unknown extra lines are ignored; the two labels decide
        self.assertEqual(self.keys, [])

    def test_trust_left_to_human_when_not_allowed(self):
        out = self.run_wait([self.TRUST_NO], False)
        self.assertEqual(out, "trust")
        self.assertEqual(self.keys, [])

    def test_answered_only_once_and_grace_period(self):
        # after Enter the dialog is still drawn for a while: keep waiting, press nothing more, then report
        out = self.run_wait([self.TRUST_NO, self.TRUST_NO, self.TRUST_YES, self.TRUST_YES], True)
        self.assertEqual(out, "trust")
        self.assertEqual(self.keys, ["Down", "Enter"])
        self.assertGreaterEqual(self.clock[0], 10)  # waited out the grace period before reporting

    def test_slow_teardown_still_reaches_ready(self):
        out = self.run_wait([self.TRUST_NO, self.TRUST_NO, self.TRUST_YES, self.TRUST_YES, self.TRUST_YES, self.READY], True)
        self.assertEqual(out, "ready")
        self.assertEqual(self.keys, ["Down", "Enter"])

    def test_other_callers_do_not_auto_trust(self):
        calls = []
        self.patch(cm, "wait_ready", lambda pane, label, project, cont, auto_trust=False: calls.append(auto_trust) or "ready")
        self.patch(cm, "launch_window", lambda *a, **k: ("@1", "%1", "0:x"))
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "pick_tmux_session", lambda s=None: "0")
        self.patch(cm, "cleanup_stale_windows", lambda p: None)
        self.patch(cm, "register", lambda *a, **k: None)
        self.patch(cm, "find_running", lambda p: None)
        proj = self.tmp / "p"
        proj.mkdir()
        cm.do_spawn(proj)  # default (restart/up/recover style)
        cm.do_spawn(proj, cont=True)
        cm.do_spawn(proj, auto_trust=True)
        self.assertEqual(calls, [False, False, True])

    def make_project(self):
        root = self.tmp / "code"
        proj = root / "p"
        (proj / ".git").mkdir(parents=True)
        (self.chan / "daemon-settings.json").write_text(json.dumps({"spawn_roots": [str(root)]}))
        return root, proj

    def test_settings(self):
        f = self.chan / "daemon-settings.json"
        root, proj = self.make_project()
        outside = self.tmp / "out"
        outside.mkdir()
        self.assertTrue(cm.auto_trust_ok(proj))
        self.assertFalse(cm.auto_trust_ok(outside))  # outside spawn_roots: never
        self.assertFalse(cm.auto_trust_ok(root))  # the root itself is not a project
        f.write_text(json.dumps({"spawn_roots": [str(root)], "auto_trust": False}))
        self.assertFalse(cm.auto_trust_ok(proj))
        f.write_text(json.dumps({"spawn_roots": [str(root)], "auto_trust": "yes"}))
        self.assertFalse(cm.auto_trust_ok(proj))  # only a real true/absent key enables
        f.write_bytes(b"\xff not json")
        self.assertFalse(cm.auto_trust_enabled())  # corrupt file fails closed
        f.unlink()
        self.assertTrue(cm.auto_trust_enabled())  # no file: default on

    def test_executable_project_config_blocks_auto_trust(self):
        root, proj = self.make_project()
        self.assertIsNone(cm.auto_trust_block_reason(proj))
        (proj / ".mcp.json").write_text("{}")
        self.assertIn(".mcp.json", cm.auto_trust_block_reason(proj))
        (proj / ".mcp.json").unlink()
        (proj / ".claude").mkdir()
        (proj / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {"allow": ["Bash"]}}))
        self.assertIsNone(cm.auto_trust_block_reason(proj))  # permissions-only settings are fine
        (proj / ".claude" / "settings.json").write_text(json.dumps({"hooks": {}}))
        self.assertIn("hooks", cm.auto_trust_block_reason(proj))
        (proj / ".claude" / "settings.json").write_text("{not json")
        self.assertIn("unreadable", cm.auto_trust_block_reason(proj))
        (proj / ".claude" / "settings.json").unlink()
        (proj / ".claude" / "hooks").mkdir()
        self.assertIn("hooks", cm.auto_trust_block_reason(proj))
        (proj / ".claude" / "hooks").rmdir()
        (proj / ".git" / "config").write_text("[core]\n\thooksPath = /tmp/x\n")
        self.assertIn("core.hookspath", cm.auto_trust_block_reason(proj))
        (proj / ".git" / "config").write_text("[core]\n\tfsmonitor = x\n")
        self.assertIn("core.fsmonitor", cm.auto_trust_block_reason(proj))
        (proj / ".git" / "config").write_text("[remote \"origin\"]\n\turl = git@x:y\n")
        self.assertIsNone(cm.auto_trust_block_reason(proj))
        import shutil as _sh
        _sh.rmtree(proj / ".git")
        (proj / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        self.assertIn("worktree", cm.auto_trust_block_reason(proj))

    def test_spawn_passes_auto_trust_and_reports_block(self):
        seen = []
        self.patch(cm, "do_spawn", lambda project, **k: seen.append(k.get("auto_trust", False)) or "trust")
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "project_dir", lambda d=None: d)
        root, proj = self.make_project()
        (proj / ".mcp.json").write_text("{}")
        out, err, code = run_out(cm.spawn, [str(proj)])
        self.assertEqual(seen, [False])
        self.assertIn("not auto-trusting", err)
        self.assertIn(".mcp.json", err)
        (proj / ".mcp.json").unlink()
        run_out(cm.spawn, [str(proj)])
        self.assertEqual(seen, [False, True])


class TestSpawnRoots(Base):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "code"
        (self.root / "known").mkdir(parents=True)
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()
        self.started = []
        self.patch(cm, "do_spawn", lambda project, **k: self.started.append(project) or "ready")
        self.patch(cm.shutil, "which", lambda n: "/bin/tmux")
        self.patch(cm, "project_dir", lambda d=None: d)
        self.settings({"spawn_roots": [str(self.root)]})

    def settings(self, d):
        (self.chan / "daemon-settings.json").write_text(json.dumps(d))

    def spawn(self, args, daemon=True):
        env = {"CLAUDE_MATRIX_FROM_DAEMON": "1"} if daemon else {}
        with mock.patch.dict(os.environ, env):
            return run_out(cm.spawn, list(args))

    def test_default_root_is_home_code(self):
        (self.chan / "daemon-settings.json").unlink()
        self.assertEqual(cm.spawn_roots(), [p for p in [(Path.home() / "Code").resolve()] if p.is_dir()])

    def test_invalid_entries_ignored(self):
        self.settings({"spawn_roots": ["relative/x", 5, "/nonexistent-zzz", str(self.root), "~nouser-zzz/x"]})
        self.assertEqual(cm.spawn_roots(), [self.root])
        self.settings({"spawn_roots": "nope"})
        self.assertEqual(cm.spawn_roots(), [])  # a present-but-invalid key refuses everything not known
        self.settings({"other": 1})  # key absent: the default applies
        self.assertEqual(cm.spawn_roots(), [p for p in [(Path.home() / "Code").resolve()] if p.is_dir()])

    def test_daemon_refuses_outside_roots_existing_and_create(self):
        for args in ([str(self.elsewhere)], [str(self.tmp / "new"), "--create"], ["/etc"]):
            out, err, code = self.spawn(args)
            self.assertEqual(code, 1, args)
            self.assertIn("spawn root", err)
        self.assertEqual(self.started, [])
        self.assertFalse((self.tmp / "new").exists())

    def test_daemon_allows_under_root(self):
        out, err, code = self.spawn([str(self.root / "known")])
        self.assertIsNone(code, err)
        out, err, code = self.spawn([str(self.root / "fresh"), "--create"])
        self.assertIsNone(code, err)
        self.assertEqual(self.started, [self.root / "known", self.root / "fresh"])

    def test_symlink_escape_refused(self):
        os.symlink(self.elsewhere, self.root / "link")
        out, err, code = self.spawn([str(self.root / "link")])
        self.assertEqual(code, 1)
        self.assertEqual(self.started, [])

    def test_daemon_allows_known_project_anywhere(self):
        cm.register(self.elsewhere, "0", [])
        out, err, code = self.spawn([str(self.elsewhere)])
        self.assertIsNone(code, err)
        self.assertEqual(self.started, [self.elsewhere])

    def test_cli_unchanged(self):
        out, err, code = self.spawn([str(self.elsewhere)], daemon=False)
        self.assertIsNone(code, err)
        self.assertEqual(self.started, [self.elsewhere])

    def test_spawn_timeout_exits_nonzero(self):
        self.patch(cm, "do_spawn", lambda project, **k: "timeout")
        out, err, code = self.spawn([str(self.elsewhere)], daemon=False)
        self.assertEqual(code, 1)
        self.patch(cm, "do_spawn", lambda project, **k: "trust")
        self.assertIsNone(self.spawn([str(self.elsewhere)], daemon=False)[2])


class TestTmuxTimeout(unittest.TestCase):
    def test_timeout_is_a_clean_failure(self):
        def boom(argv, **kw):
            self.assertEqual(kw["timeout"], cm.TMUX_TIMEOUT)
            raise cm.subprocess.TimeoutExpired(argv, kw["timeout"])
        with mock.patch.object(cm.subprocess, "run", boom):
            r = ORIG_TMUX("list-panes", check=True)
        self.assertEqual(r.returncode, 124)
        self.assertIn("timed out", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(cm.TMUX_TIMEOUT, 10)


class TestLockPerThread(Base):
    def test_other_thread_does_not_inherit_reentrancy(self):
        res = []
        with cm.lifecycle_lock() as got:
            self.assertTrue(got)

            def other():
                with cm.lifecycle_lock(wait=0) as g:
                    res.append((g, cm._depth()))
            t = threading.Thread(target=other)
            t.start()
            t.join()
        self.assertEqual(res, [(False, 0)])
        with cm.lifecycle_lock():
            with cm.lifecycle_lock(wait=0) as g:  # same thread: still re-entrant
                self.assertTrue(g)
        self.assertEqual(cm._depth(), 0)


class TestScrubMore(Base):
    def test_json_quoted_and_bearer_and_literal(self):
        S = cm.scrub
        self.assertNotIn("abc123def", S('{"access_token": "abc123def", "x": 1}'))
        self.assertIn('"x": 1', S('{"access_token": "abc123def", "x": 1}'))
        self.assertNotIn("Zm9vYmFyYmF6cXV4", S("Authorization: Bearer Zm9vYmFyYmF6cXV4.abc-def"))
        self.assertNotIn("longsecretvalue12345", S("Bearer longsecretvalue12345"))
        (self.chan / ".env").write_text("MATRIX_HOMESERVER_URL=https://h\nMATRIX_ACCESS_TOKEN=opaque-literal-9876\n")
        self.assertEqual(S("leak opaque-literal-9876 here"), "leak *** here")
        with mock.patch.dict(os.environ, {"MATRIX_ACCESS_TOKEN": "fromenv-token-1234"}):
            self.assertEqual(S("a fromenv-token-1234 b"), "a *** b")
        (self.chan / ".env").write_text("MATRIX_ACCESS_TOKEN=abc\n")  # too short to be a token: not blindly replaced
        self.assertEqual(S("abc"), "abc")


class TestGiveUpReset(unittest.TestCase):
    def test_flag_cleared_before_it_was_ever_observed_resets_budget(self):
        c = Clock()
        TestPlanTickRateLimit().crash_cycle(c, 3)
        c.tick([ob(rc=137)])
        acts = c.tick([ob(rc=137)])
        self.assertEqual(kinds(acts), ["set_attention", "notify"])
        self.assertIs(c.mem.gave_up["/p/a"], False)  # flag requested, not yet seen in the registry
        # the operator clears it (!up/!resume) before the watcher ever saw it set
        acts = c.tick([ob(rc=137, attention=False)])
        self.assertNotIn("/p/a", c.mem.gave_up)
        self.assertEqual(kinds(acts), ["recover"])  # fresh budget: this is attempt 1, not a repeated give-up
        self.assertEqual(len(c.mem.attempts["/p/a"]), 1)

    def test_observed_flag_then_cleared_still_resets(self):
        c = Clock()
        c.mem.gave_up["/p/a"] = True
        c.mem.attempts["/p/a"] = [c.now]
        c.tick([ob(rc=137, attention=False)])
        self.assertNotIn("/p/a", c.mem.attempts)


class TestMxGuard(unittest.TestCase):
    def load(self):
        import importlib.util as u
        spec = u.spec_from_file_location("mxmod", SCRIPT.parent.parent / "dev" / "mx.py")
        m = u.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_cleanup_refuses_real_rooms(self):
        m = self.load()
        d = Path(tempfile.mkdtemp(prefix="cmmx-"))
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        real, harness = d / "real", d / "harness"
        real.mkdir()
        harness.mkdir()
        (real / "rooms.json").write_text(json.dumps({"/a": {"room_id": "!real1:s"}}))
        (real / "control.json").write_text(json.dumps({"room_id": "!realctl:s"}))
        (harness / "rooms.json").write_text(json.dumps({"/x": {"room_id": "!mine:s"}, "/y": {"room_id": "!real1:s"}}))
        (harness / "control.json").write_text(json.dumps({"room_id": "!realctl:s"}))
        todo, refused = m.cleanup_plan(harness, real)
        self.assertEqual(todo, ["!mine:s"])
        self.assertEqual(sorted(refused), ["!real1:s", "!realctl:s"])
        self.assertEqual(m.cleanup_plan(harness, d / "missing")[1], [])  # no real state: nothing protected


class TestRealV10Fixtures(unittest.TestCase):
    """Scrubbed captures of REAL claude 2.1.348 at 80x24 (V10 smoke test)."""
    C = staticmethod(cm.classify_text)

    def fx(self, name):
        return (FIXTURES / f"real-{name}.ansi.txt").read_text()

    def test_classification_table(self):
        for name, want in [("prose-spinner-lookalike", "idle"), ("slash-menu-draft", "draft"),
                           ("exit-typed-menu-open", "draft"), ("permission-dialog", "blocked"),
                           ("busy-background-agent", "busy"), ("cost-panel", "unknown")]:
            self.assertEqual(self.C(self.fx(name)), want, name)

    def test_prompt_echo_with_spinner_lookalike_is_not_busy(self):
        # the user's own prompt echoed in the transcript wraps with an indent: "  ✻ Working… (27s · ..."
        txt = self.fx("prose-spinner-lookalike")
        self.assertRegex(txt, r"\n\s+\S*\u273b\S* Working\u2026 \(27s")
        self.assertEqual(self.C(txt), "idle")

    def test_graceful_exit_gate_holds_on_real_menu(self):
        txt = self.fx("exit-typed-menu-open")  # /exit typed, slash menu open above the box
        self.assertEqual(self.C(txt), "draft")
        self.assertEqual(cm.box_input(txt), "/exit")
        self.assertEqual(cm.box_input(self.fx("slash-menu-draft")), "/co")

    def test_panel_has_no_box(self):
        self.assertIsNone(cm.box_input(self.fx("cost-panel")))


class TestSpinnerProse(unittest.TestCase):
    C = staticmethod(cm.classify_text)

    def test_prose_lines_stay_idle(self):
        for line in ("\u25cf The spinner looks like \u273b Working\u2026 (27s",
                     "\u25cf Done. Waiting\u2026 (5s timeout)",
                     "  - retrying\u2026 (3s backoff)",
                     "\u276f why does it say Thinking\u2026 (12s"):
            self.assertEqual(self.C(screen("", mid=line + "\n")), "idle", line)

    def test_every_real_glyph_is_busy(self):
        for g in "\u00b7\u2722\u2733\u2736\u273b\u273d*":
            self.assertEqual(self.C(screen("", mid=f"{g} Working\u2026 (2m 5s)\n")), "busy", g)


class TestGiveUpWriteFailure(WatcherBase):
    def setUp(self):
        super().setUp()
        self.settings(auto_recover=True)
        cm.register(Path("/p/a"), "0", [])
        self.obs = [ob(rc=137)]
        self.w.mem.attempts["/p/a"] = [self.clock[0]] * 3
        self.real_update = cm.update_registry

    def test_failed_write_never_recovers_reposts_or_resets(self):
        def boom(*a, **k):
            raise OSError("disk full")
        self.patch(cm, "update_registry", boom)
        for _ in range(6):
            self.tick()
        self.assertEqual(self.runs, [])
        self.assertEqual(len(self.sent), 1)  # the give-up notice, once
        self.assertEqual(len(self.w.mem.attempts["/p/a"]), 3)
        self.assertEqual(self.w.mem.gave_up["/p/a"], "retry")
        self.patch(cm, "update_registry", self.real_update)  # the write recovers: it is retried and lands
        self.tick()
        self.assertTrue(cm.load_registry()["/p/a"]["attention"].startswith("crash loop"))
        self.assertEqual(self.runs, [])
        self.assertEqual(len(self.sent), 1)

    def test_unregistered_key_write_false_is_retried_not_reset(self):
        self.patch(cm, "update_registry", lambda *a, **k: False)
        for _ in range(5):
            self.tick()
        self.assertEqual(self.runs, [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.w.mem.gave_up["/p/a"], "retry")

    def test_operator_clear_after_successful_write_resets(self):
        self.tick()
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.obs = [ob(rc=137, attention=True)]  # the registry now shows the flag
        self.tick()
        self.assertIs(self.w.mem.gave_up["/p/a"], True)
        self.obs = [ob(rc=137, attention=False)]  # operator !up/!resume
        self.tick()
        self.assertNotIn("/p/a", self.w.mem.gave_up)
        self.tick()
        self.assertEqual(len(self.runs), 1)  # fresh budget: recovery attempted again
        self.assertEqual(len(self.w.mem.attempts["/p/a"]), 1)


class TestSpawnToplevel(TestSpawnRoots):
    def test_git_toplevel_outside_roots_refused(self):
        sub = self.root / "known"
        self.patch(cm, "project_dir", lambda d=None: self.elsewhere if d == sub else d)
        out, err, code = self.spawn([str(sub)])
        self.assertEqual(code, 1)
        self.assertEqual(self.started, [])
        self.patch(cm, "project_dir", lambda d=None: self.root / "known" if d == sub else d)
        self.assertIsNone(self.spawn([str(sub)])[2])
        cm.register(self.elsewhere, "0", [])  # a known toplevel is fine
        self.patch(cm, "project_dir", lambda d=None: self.elsewhere if d == sub else d)
        self.assertIsNone(self.spawn([str(sub)])[2])


class TestStopMessages(Base):
    def test_uncertain_vs_timeout_wording(self):
        proj = Path("/p/a")
        cm.register(proj, "0", [])
        self.patch(cm, "resolve_target", lambda a: proj)
        self.patch(cm, "find_running", lambda p: 5)
        for res, want in (("uncertain", "could not confirm /exit was accepted"), ("timeout", "did not exit within")):
            self.patch(cm, "graceful_exit", lambda pid, r=res: r)
            out, err, code = run_out(cm.cmd_stop, ["a"])
            self.assertEqual(code, 1)
            self.assertIn(want, err)
            self.assertIn(str(proj), cm.load_registry())

    def test_graceful_exit_timeout_value(self):
        self.patch(cm, "session_pane", lambda pid, panes=None: ("%9", "0:w"))
        self.patch(cm.time, "sleep", lambda s: None)
        t = iter(range(0, 1000, 10))
        self.patch(cm.time, "monotonic", lambda: next(t))
        self.patch(cm, "proc_alive", lambda pid: True)
        self.patch(cm, "classify", lambda pane: "idle")
        self.patch(cm, "capture_pane", lambda pane, history=0, ansi=True: (False, screen("/exit")))
        self.assertEqual(cm.graceful_exit(5), "timeout")


class TestLauncherFileMode(unittest.TestCase):
    """The systemd unit and every tmux window exec bin/claude-matrix directly: it must stay executable.

    An atomic edit (write a temp file, then mv over) silently drops the mode bit, which makes restarts
    and daemon starts fail with 'Permission denied'.
    """

    def test_launcher_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK), f"{SCRIPT} lost its executable bit (chmod 755)")
        self.assertTrue(SCRIPT.read_bytes().startswith(b"#!"), "launcher needs a shebang")


if __name__ == "__main__":
    unittest.main()
