"""The built-in openers, `tn ask --open auto|tmux|iterm2 LINE` (ADR-052): tmux and iTerm2 are faked by a recorder that
stands in for `subprocess.run`, so nothing here opens a pane."""

import subprocess
from pathlib import Path

import pytest

from todonauta import ask
from todonauta.ask import openers

UUID = "0F3C2E9A-1B2C-4D5E-8F90-123456789ABC"
ITERM = {"ITERM_SESSION_ID": f"w0t1p2:{UUID}", "PATH": "/opt/bin:/usr/bin", "TN_ASK_KEYS": ",mtx",
         "XDG_CONFIG_HOME": "/home/me/.config", "SECRET_TOKEN": "x", "LANG": "es_AR.UTF-8"}
TMUX = {"TMUX": "/tmp/tmux-501/default,123,0", "TMUX_PANE": "%3", "PATH": "/opt/bin:/usr/bin"}
PANE_TTY = "/dev/ttys004"  # the tty of the pane ITERM names, and an ancestor's unless a test says otherwise


class Terminal:
    """Plays tmux and osascript: runs the split's script at once (as the pane would), then answers the polls."""

    def __init__(self, closes_itself=True, split_fails=False, run_line=True, gone_after=None, tty=PANE_TTY, moved=None,
                 error="(-1719)"):
        self.calls, self.scripts = [], []
        self.closes_itself, self.split_fails, self.run_line, self.gone_after, self.tty = (
            closes_itself, split_fails, run_line, gone_after, tty)
        self.moved, self.error = dict(moved or {}), error  # mode -> looks that fail first (a tab moved)
        self.checks = 0
        self.alive = False

    def done(self, out="", code=0, err=""):
        return subprocess.CompletedProcess([], code, out, err)

    def start(self, command):
        script = Path(command.split(" ", 1)[1])
        self.scripts.append(script.read_text())
        self.alive = True
        if self.run_line:
            subprocess.run(["/bin/sh", str(script)], check=True)
            self.alive = not self.closes_itself

    def __call__(self, argv, **_):
        self.calls.append(argv)
        if argv[0] == "tmux":
            if argv[1] == "split-window":
                if self.split_fails:
                    return self.done(code=1, err="no server running")
                self.start(argv[-1])
                return self.done("%9\n")
            if argv[1] == "list-panes":
                return self.done("%3 0\n" + ("%9 1\n" if self.alive else ""))
            if argv[1] == "kill-pane":
                self.alive = False
                return self.done()
        if argv[0] == "osascript":
            mode = argv[3]
            if self.moved.get(mode):
                self.moved[mode] -= 1
                return self.done(code=1, err=f"88:120: execution error: iTerm got an error: {self.error}\n")
            if mode == "split":
                if self.split_fails:
                    return self.done("gone\n")
                if self.tty not in argv[6:]:  # the calling session's pane is held by another terminal
                    return self.done(f"elsewhere {self.tty}\n")
                self.start(argv[5])
                return self.done("NEW-SESSION\n")
            if mode == "close":
                was, self.alive = self.alive, False
                return self.done("closed\n" if was else "gone\n")
            if mode == "there":
                self.checks += 1
                if self.gone_after is not None and self.checks >= self.gone_after:
                    self.alive = False
                return self.done("there\n" if self.alive else "gone\n")
        raise AssertionError(f"unexpected call {argv}")


def run_open(kind, env, terminal, line="echo hi", ttys=(PANE_TTY,)):
    return openers.open_split(kind, line, env, run=terminal, sleep=lambda seconds: None, ttys=ttys)


@pytest.mark.parametrize("env, kind", [(TMUX, "tmux"), (ITERM, "iterm2"), ({**ITERM, **TMUX}, "tmux"),
                                       ({"ITERM_SESSION_ID": "w0t1p2"}, None), ({}, None)])
def test_detect_prefers_tmux_and_needs_a_real_iterm2_id(env, kind):
    assert openers.detect(env) == kind


@pytest.mark.parametrize("opener, env, ttys, ok", [
    ("'/x y/tn' ask --open auto", {}, [PANE_TTY], False),
    ("'/x y/tn' ask --open auto", ITERM, [PANE_TTY], True),
    ("'/x y/tn' ask --open auto", ITERM, [], False),  # an inherited id: no terminal started this process
    ("/x/tn ask --open iterm2", ITERM, [], False),
    ("/x/tn ask --open auto", TMUX, [], True),  # tmux names its pane by $TMUX_PANE: no tty walk
    ("/x/tn ask --open tmux", ITERM, [PANE_TTY], False),
    ("/x/tn ask --open iterm2", ITERM, [PANE_TTY], True),
    ("my-split --wait", {}, [], True),  # a user's own opener: nothing to tell
    ("unbalanced 'quote", {}, [], True),
])
def test_usable_says_no_only_for_a_built_in_with_no_terminal(opener, env, ttys, ok):
    assert openers.usable(opener, env, ttys) is ok


def test_the_caller_s_ttys_come_from_the_real_ps_walk():
    # Under pytest there may be no terminal at all, so only the shape is checked.
    assert all(tty.startswith("/dev/") for tty in openers.caller_ttys())


def test_the_line_runs_with_the_caller_s_variables_and_no_others(tmp_path):
    ran = tmp_path / "ran"
    text = openers.script_text("nvim 'a b.md'", {**ITERM, "BAD-NAME": "x", "XDG_STATE_HOME": "/s t"}, ran)
    assert "export TN_ASK_KEYS=,mtx\n" in text and "export PATH=/opt/bin:/usr/bin\n" in text
    assert "export XDG_STATE_HOME='/s t'\n" in text and "export LANG=es_AR.UTF-8\n" in text
    assert "SECRET_TOKEN" not in text and "ITERM_SESSION_ID" not in text and "BAD-NAME" not in text
    assert text.endswith(f"nvim 'a b.md'\n: > {ran}\n")


def test_tmux_splits_beside_the_calling_pane_and_waits_for_it(tmp_path):
    terminal = Terminal(closes_itself=False)  # remain-on-exit keeps it: it is killed
    marker = tmp_path / "out"
    assert run_open("auto", TMUX, terminal, f"echo $PATH > {marker}") == 0
    assert marker.read_text() == "/opt/bin:/usr/bin\n"
    split = terminal.calls[0]
    assert split[:2] == ["tmux", "split-window"] and split[split.index("-t") + 1] == "%3"
    assert split[-1].startswith("/bin/sh ") and ["tmux", "kill-pane", "-t", "%9"] in terminal.calls
    assert not Path(split[-1].split(" ", 1)[1]).exists()  # the script is cleaned up


def test_tmux_returns_when_the_pane_is_gone(tmp_path):
    terminal = Terminal(closes_itself=True)
    assert run_open("tmux", TMUX, terminal) == 0
    assert not any(call[1] == "kill-pane" for call in terminal.calls)


def test_iterm2_splits_the_calling_session_not_the_front_window(tmp_path):
    terminal = Terminal(closes_itself=True)
    marker = tmp_path / "out"
    assert run_open("auto", ITERM, terminal, f"echo $TN_ASK_KEYS > {marker}") == 0
    split = terminal.calls[0]
    assert split[:2] == ["osascript", "-e"] and split[3:5] == ["split", UUID]
    assert marker.read_text() == ",mtx\n"  # the caller's variables reached the line
    assert terminal.calls[-1][3:5] == ["close", "NEW-SESSION"]  # already gone: harmless


def test_iterm2_hands_the_caller_s_ttys_to_the_split_after_the_line():
    terminal = Terminal()
    assert run_open("iterm2", ITERM, terminal, ttys=["/dev/ttys011", PANE_TTY]) == 0
    assert terminal.calls[0][6:] == ["/dev/ttys011", PANE_TTY]


def test_iterm2_does_not_split_a_pane_another_terminal_holds(capsys):
    terminal = Terminal(tty="/dev/ttys011")  # a stale $ITERM_SESSION_ID: its pane is not this process's
    assert run_open("auto", ITERM, terminal) == 2
    assert len(terminal.calls) == 1 and terminal.scripts == []  # no close, no poll, the line never ran
    err = capsys.readouterr().err
    assert "/dev/ttys011" in err and "stale" in err


def test_iterm2_with_no_terminal_above_it_asks_iterm2_nothing(capsys):
    terminal = Terminal()  # AppleScript could start iTerm2 for a process no terminal started
    assert run_open("auto", ITERM, terminal, ttys=[]) == 2
    assert terminal.calls == [] and "inherited" in capsys.readouterr().err


def test_iterm2_a_line_over_before_the_split_returns_is_done(tmp_path):
    calls = []

    def quick(argv, **_):
        calls.append(argv)
        subprocess.run(["/bin/sh", argv[5].split(" ", 1)[1]], check=True)
        return subprocess.CompletedProcess([], 0, "ended\n", "")
    marker = tmp_path / "out"
    assert run_open("iterm2", ITERM, quick, f"echo ran > {marker}") == 0
    assert len(calls) == 1 and marker.read_text() == "ran\n"


def test_iterm2_closes_a_session_its_profile_keeps_open():
    terminal = Terminal(closes_itself=False)
    assert run_open("iterm2", ITERM, terminal) == 0
    assert terminal.calls[-1][3:5] == ["close", "NEW-SESSION"] and not terminal.alive


def test_iterm2_returns_when_the_split_is_closed_by_hand():
    terminal = Terminal(run_line=False, gone_after=2)  # the line never ends: the user closed the pane
    assert run_open("iterm2", ITERM, terminal) == 0
    assert terminal.checks == 2


def osascript_calls(terminal, mode):
    return [call for call in terminal.calls if call[0] == "osascript" and call[3] == mode]


@pytest.mark.parametrize("error", ["(-1719)", "(-1728)"])
def test_iterm2_looks_again_when_a_tab_moved_under_the_poll(error):
    terminal = Terminal(run_line=False, gone_after=1, moved={"there": 2}, error=error)  # FaustiMode moved a tab twice
    assert run_open("iterm2", ITERM, terminal) == 0  # not exit 2 while the form is still open
    assert len(osascript_calls(terminal, "there")) == 3 and terminal.checks == 1


def test_iterm2_a_split_looked_up_again_splits_once():
    terminal = Terminal(moved={"split": 2})
    assert run_open("iterm2", ITERM, terminal) == 0
    assert len(osascript_calls(terminal, "split")) == 3 and len(terminal.scripts) == 1


def test_iterm2_gives_up_after_the_retries(capsys):
    terminal = Terminal(run_line=False, moved={"there": openers.RETRIES})
    assert run_open("iterm2", ITERM, terminal) == 2
    assert len(osascript_calls(terminal, "there")) == openers.RETRIES
    assert "osascript (there) failed" in capsys.readouterr().err


def test_iterm2_does_not_retry_another_error(capsys):
    terminal = Terminal(moved={"split": 1}, error="(-600)")  # iTerm2 is not running: no tab moved
    assert run_open("iterm2", ITERM, terminal) == 2
    assert len(terminal.calls) == 1 and terminal.scripts == [] and "(-600)" in capsys.readouterr().err


@pytest.mark.parametrize("kind, env", [("auto", {}), ("iterm2", {}), ("auto", {"ITERM_SESSION_ID": "junk"})])
def test_no_terminal_is_exit_2_at_once(kind, env, capsys):
    terminal = Terminal()
    assert run_open(kind, env, terminal) == 2
    assert terminal.calls == [] and "tn ask --open" in capsys.readouterr().err


@pytest.mark.parametrize("env", [TMUX, ITERM])
def test_a_split_that_fails_is_exit_2(env, capsys):
    assert run_open("auto", env, Terminal(split_fails=True)) == 2
    assert "tn ask --open auto:" in capsys.readouterr().err


def test_a_missing_tool_is_exit_2(capsys):
    def missing(argv, **_):
        raise FileNotFoundError(argv[0])
    assert run_open("tmux", TMUX, missing) == 2


def test_tn_ask_open_through_the_command_line(monkeypatch):
    seen = []
    monkeypatch.setattr(openers, "open_split", lambda kind, line, env: seen.append((kind, line)) or 0)
    assert ask.main(["--open", "auto", "sh -c 'nvim x'"], {}) == 0
    assert seen == [("auto", "sh -c 'nvim x'")]
    with pytest.raises(SystemExit):
        ask.main(["--open", "auto"], {})
