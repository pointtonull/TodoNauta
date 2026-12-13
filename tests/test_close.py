"""`tn close`: the last step of `/done`, which closes the session it runs in once the turn has ended.

Every test points the closer at a temporary sessions folder (the module's constants and, for the commands run as
subprocesses, TN_CLOSE_SESSIONS_DIR), so the session running the suite is never found, never armed.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from importlib.resources import files

import pytest

from todonauta import close

SID = "6c52ce26-10fa-43b5-b867-f3edfa192309"
START_RAW = "Sun Dec  6 18:01:20 2026"  # as Claude Code writes procStart: ps pads a one-digit day
START = " ".join(START_RAW.split())  # what process_start returns


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """The closer reads and logs only inside tmp_path, here and in any command a test starts."""
    monkeypatch.setattr(close, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(close, "LOG", tmp_path / "close.log")
    monkeypatch.setenv("TN_CLOSE_SESSIONS_DIR", str(tmp_path))
    monkeypatch.setenv("TN_CLOSE_LOG", str(tmp_path / "close.log"))


def write_record(directory, pid, **fields):
    record = {"pid": pid, "sessionId": SID, "procStart": START_RAW, "kind": "interactive", "entrypoint": "cli", "status": "busy"} | fields
    (directory / f"{pid}.json").write_text(json.dumps(record))


def set_env(monkeypatch, pid, sid=SID):
    monkeypatch.setenv("CLAUDE_PID", str(pid))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)


def tn(*args, env, timeout=20):
    return subprocess.run([sys.executable, "-m", "todonauta", "close", *args], env=env, capture_output=True, text=True, timeout=timeout)


# own_session: only a live interactive CLI session of this very process is closable


def test_own_session_accepts_a_live_interactive_session(tmp_path, monkeypatch):
    write_record(tmp_path, 4242)
    set_env(monkeypatch, 4242)
    monkeypatch.setattr(close, "process_start", lambda pid: START)
    assert close.own_session() == (4242, SID, START)


def test_own_session_outside_claude_is_refused(monkeypatch):
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    with pytest.raises(close.NotClosable, match="not run from a Claude Code session"):
        close.own_session()


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        ({"sessionId": "another"}, "runs session another"),
        ({"kind": "headless"}, "only an interactive CLI session"),
        ({"entrypoint": "desktop"}, "only an interactive CLI session"),
    ],
)
def test_own_session_refuses_what_is_not_this_session(tmp_path, monkeypatch, fields, text):
    write_record(tmp_path, 4242, **fields)
    set_env(monkeypatch, 4242)
    monkeypatch.setattr(close, "process_start", lambda pid: START)
    with pytest.raises(close.NotClosable, match=text):
        close.own_session()


def test_own_session_refuses_a_recycled_pid(tmp_path, monkeypatch):
    write_record(tmp_path, 4242)
    set_env(monkeypatch, 4242)
    monkeypatch.setattr(close, "process_start", lambda pid: "Mon Dec  7 09:00:00 2026")
    with pytest.raises(close.NotClosable, match="not the process that started"):
        close.own_session()


def test_own_session_without_a_session_file_is_refused(monkeypatch):
    set_env(monkeypatch, 4242)
    with pytest.raises(close.NotClosable, match="no session file"):
        close.own_session()


# watch: close only after `idle` held for the settle time


class Clock:
    """A fake clock: every sleep moves it on, and `statuses` gives the status each poll reads."""

    def __init__(self, monkeypatch, statuses, **record):
        self.now, self.polls, self.statuses, self.record = 0.0, 0, list(statuses), record
        monkeypatch.setattr(close, "read_record", self.read)
        monkeypatch.setattr(close, "process_start", lambda pid: START)

    def read(self, pid):
        status = self.statuses[min(self.polls, len(self.statuses) - 1)]
        self.polls += 1
        if status is None:
            return None
        return {"sessionId": SID, "status": status} | self.record

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def run_watch(fake, **kw):
    return close.watch(4242, SID, START, clock=fake.clock, sleep=fake.sleep, **kw)


def test_watch_waits_for_busy_to_end_then_settles(monkeypatch):
    fake = Clock(monkeypatch, ["busy"] * 4 + ["idle"])
    assert run_watch(fake, settle=3, interval=0.5, max_wait=60) == "idle"
    assert fake.now >= 2 + 3  # 4 busy polls at 0.5 s, then 3 s of idle


def test_watch_a_busy_blip_during_the_settle_starts_it_again(monkeypatch):
    fake = Clock(monkeypatch, ["idle", "idle", "busy"] + ["idle"])  # a Stop hook sends it back once
    assert run_watch(fake, settle=3, interval=0.5, max_wait=60) == "idle"
    assert fake.now >= 1 + 3  # the first 1 s of idle did not count


def test_watch_does_not_treat_waiting_as_idle(monkeypatch):
    fake = Clock(monkeypatch, ["waiting"])
    assert run_watch(fake, settle=1, interval=0.5, max_wait=5) == "timeout"


def test_watch_gives_up_when_the_turn_never_ends(monkeypatch):
    fake = Clock(monkeypatch, ["busy"])
    assert run_watch(fake, settle=3, interval=0.5, max_wait=10) == "timeout"
    assert fake.now >= 10


def test_watch_stops_when_the_session_id_changes(monkeypatch):
    fake = Clock(monkeypatch, ["idle"], sessionId="after-clear")
    assert run_watch(fake, settle=1, interval=0.5, max_wait=60) == "replaced"


def test_watch_stops_when_the_session_file_is_gone(monkeypatch):
    fake = Clock(monkeypatch, ["busy", None])
    assert run_watch(fake, settle=1, interval=0.5, max_wait=60) == "ended"


def test_watch_stops_when_the_pid_now_belongs_to_another_process(monkeypatch):
    fake = Clock(monkeypatch, ["idle"])
    monkeypatch.setattr(close, "process_start", lambda pid: "Mon Dec  7 09:00:00 2026")
    assert run_watch(fake, settle=1, interval=0.5, max_wait=60) == "ended"


# main: what arming starts


def test_arming_starts_one_detached_waiter_of_this_module(tmp_path, monkeypatch, capsys):
    write_record(tmp_path, 4242)
    set_env(monkeypatch, 4242)
    monkeypatch.setattr(close, "process_start", lambda pid: START)
    started = []
    monkeypatch.setattr(close, "spawn", started.append)
    assert close.main([]) == 0
    assert started == [[sys.executable, "-P", "-m", "todonauta.close", "--settle", "3.0", "--max-wait", "15.0",
                        "--worker", "4242", SID, START]]
    assert capsys.readouterr().out.startswith("tn close: armed: session ")


@pytest.mark.parametrize("argv", [["--dry-run"], []])
def test_nothing_is_started_when_there_is_nothing_to_arm(monkeypatch, argv):
    calls = []
    monkeypatch.setattr(close, "spawn", calls.append)
    if argv:  # a dry run of a closable session
        monkeypatch.setattr(close, "own_session", lambda: (4242, SID, START))
    else:  # a refusal
        monkeypatch.delenv("CLAUDE_PID", raising=False)
    assert close.main(argv) in (0, 2)
    assert calls == []


# terminate and the whole command, against a real dummy process


@pytest.fixture()
def dummy():
    """A `sleep` standing in for claude; a thread reaps it so a killed one is gone, not a zombie `ps` still lists."""
    proc = subprocess.Popen(["sleep", "60"])
    threading.Thread(target=proc.wait, daemon=True).start()
    yield proc
    if proc.poll() is None:
        proc.kill()


def test_terminate_sends_sigterm_to_the_same_process(dummy):
    assert close.terminate(dummy.pid, close.process_start(dummy.pid), grace=5) is True
    assert dummy.poll() is not None


def test_terminate_leaves_a_process_that_is_not_the_one_it_was_armed_for(dummy):
    assert close.terminate(dummy.pid, "Mon Dec  7 09:00:00 2026") is True  # "gone" as far as this session goes
    assert dummy.poll() is None


def dummy_env(dummy):
    return os.environ | {"CLAUDE_PID": str(dummy.pid), "CLAUDE_CODE_SESSION_ID": SID}


def test_tn_close_closes_the_session_after_it_goes_idle(tmp_path, dummy):
    started = close.process_start(dummy.pid)
    write_record(tmp_path, dummy.pid, procStart=started, status="busy")
    armed = tn("--settle", "0.6", env=dummy_env(dummy))
    assert armed.returncode == 0, armed.stderr
    assert "armed" in armed.stdout
    time.sleep(1.5)
    assert dummy.poll() is None, "closed while the turn was still running"
    write_record(tmp_path, dummy.pid, procStart=started, status="idle")
    for _ in range(40):
        if dummy.poll() is not None:
            break
        time.sleep(0.25)
    assert dummy.poll() is not None, "not closed after idle"
    log = tmp_path / "close.log"
    for _ in range(40):  # the worker writes its line a moment after the process is gone
        if "session ended" in log.read_text():
            break
        time.sleep(0.25)
    assert "session ended" in log.read_text()


def test_tn_close_refuses_outside_a_session(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID")}
    out = tn(env=env)
    assert out.returncode == 2
    assert "tn close: not run from a Claude Code session" in out.stderr
    assert not (tmp_path / "close.log").exists()


def test_tn_close_dry_run_starts_nothing(tmp_path, dummy):
    write_record(tmp_path, dummy.pid, procStart=close.process_start(dummy.pid), status="idle")
    out = tn("--dry-run", env=dummy_env(dummy))
    assert out.returncode == 0 and out.stdout.startswith("tn close: would arm: ")
    time.sleep(1)
    assert dummy.poll() is None
    assert not (tmp_path / "close.log").exists()


def test_the_log_defaults_to_the_xdg_state_folder(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "TN_CLOSE_LOG"} | {"XDG_STATE_HOME": str(tmp_path / "state")}
    code = "from todonauta import close; print(close.LOG)"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=20)
    assert out.stdout.strip() == str(tmp_path / "state" / "todonauta" / "close.log"), out.stderr


# the /done, /block and /drop commands the package carries


@pytest.mark.parametrize(
    ("name", "tools", "steps"),
    [
        # `/done !` is the user vouching for the work: it skips the check, never the list's review. Claude Code hands the
        # `!` over as `\!` in $ARGUMENTS, so both forms are named.
        (
            "done",
            "Bash(todonauta todo:*), Bash(todonauta close:*)",
            ["`todonauta todo done ", "run `todonauta close`", "**`/done !` skips this step**", "starts with `!`, or with `\\!`", "still gets it"],
        ),
        ("block", "Bash(todonauta todo:*), Bash(todonauta close:*)", ["`todonauta close --dry-run`", "`todonauta todo block ", "`todonauta close`. It returns"]),
        # [w] has no verb: the command edits the mark itself, so it needs Read and Edit
        ("drop", "Read, Edit, Bash(todonauta todo:*), Bash(todonauta close:*)", ["becomes `- [w] <text>`", "run `todonauta close`"]),
    ],
)
def test_the_session_commands_ship_and_call_todonauta_only(name, tools, steps):
    text = files("todonauta").joinpath(f"claude/commands/{name}.md").read_text(encoding="utf-8")
    assert text.startswith("---\n") and f"allowed-tools: {tools}\n" in text
    assert "disable-model-invocation: true\n" in text  # only the user's own /done, /block or /drop runs it
    assert all(step in text for step in steps)
    # `todonauta`, as the plugin's hooks run it: a foreign `tn` may come first on PATH, and what it prints may name `tn`
    assert "Run `tn` by its long name, `todonauta`, as written below and wherever what it prints names it" in text
    # Every command the steps run in backticks is `todonauta`'s, and only `tn` is named besides: none of the tools the
    # command was carried from.
    assert set(re.findall(r"`([a-z][\w.]*) [^`]*`", text)) == {"todonauta"}
    assert set(re.findall(r"`([a-z][\w.]*)`", text)) <= {"tn", "todonauta"}
