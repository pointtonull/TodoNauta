"""`tn tab idle|working` (`todonauta.tab`): the shell function's iTerm2 tab status, written with the form's writer."""

import subprocess
import threading

import pytest

from todonauta import cli, tab
from todonauta.ask import tab_status

GUID = "3A9D040D-6AD5-4841-BE36-6B7051C3374F"


class Write:
    def __init__(self, gate):
        self.gate = gate

    def wait(self, timeout=None):
        if self.gate is not None and not self.gate.wait(timeout):
            raise subprocess.TimeoutExpired("it2", timeout or 0)
        return 0

    def kill(self):
        self.gate = None


class FakeIt2:
    """Stands in for `tab_status.spawn`: logs each write; a write named in `gates` lands only once its event is set."""

    def __init__(self):
        self.calls, self.gates = [], {}

    def __call__(self, argv, **kwargs):
        status = argv[argv.index("--status") + 1]
        self.calls.append((argv, kwargs))
        return Write(self.gates.get(status))

    def statuses(self):
        return [argv[argv.index("--status") + 1] for argv, _ in self.calls]


@pytest.fixture
def env(tmp_path):
    # no CLAUDECODE: the shell function runs outside Claude Code
    return {"ITERM_SESSION_ID": f"w0t3p0:{GUID}", "ITERM2_COOKIE": "spent", "XDG_STATE_HOME": str(tmp_path / "state"),
            "PATH": "/usr/bin:/bin"}


@pytest.fixture
def it2(monkeypatch):
    fake = FakeIt2()
    monkeypatch.setattr(tab_status, "spawn", fake)
    monkeypatch.setattr(tab_status, "it2", lambda env: "/fake/it2")
    return fake


@pytest.mark.parametrize("status, flags", [("idle", tab_status.IDLE), ("working", tab_status.WORKING_PLAIN)])
def test_a_write_names_the_pane_and_uses_iterm2s_palette(env, it2, status, flags):
    assert tab.main([status], env=env) == 0
    ((argv, kwargs),) = it2.calls
    assert argv == ["/fake/it2", "session", "set-status", "--session", GUID, *flags]
    assert "ITERM2_COOKIE" not in kwargs["env"]  # a spent cookie fails it2 without a word
    assert kwargs["stdout"] == subprocess.DEVNULL


def test_working_is_a_plain_status_that_no_turn_ends(env, it2):
    tab.main(["working"], env=env)
    ((argv, _),) = it2.calls
    assert "--expires-on" not in argv and "--turn-open" not in argv  # no Claude turn is open in the shell
    assert tab_status.WORKING[: len(tab_status.WORKING_PLAIN)] == tab_status.WORKING_PLAIN  # the form's colours


@pytest.mark.parametrize("session", [None, "", "not-an-iterm2-id"], ids=["not in iTerm2", "empty", "malformed"])
def test_no_write_outside_an_iterm2_pane(env, it2, session):
    if session is None:
        del env["ITERM_SESSION_ID"]
    else:
        env["ITERM_SESSION_ID"] = session
    assert tab.main(["idle"], env=env) == 0
    assert it2.calls == []


def test_no_write_without_it2(env, monkeypatch, tmp_path):
    spawned = []
    monkeypatch.setattr(tab_status, "spawn", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(tab_status, "BUNDLED", str(tmp_path / "missing"))
    env["PATH"] = str(tmp_path / "empty")
    assert tab.main(["idle"], env=env) == 0
    assert spawned == []


def test_an_unknown_status_is_refused(env, it2):
    with pytest.raises(SystemExit) as stop:
        tab.main(["busy"], env=env)
    assert stop.value.code == 2 and it2.calls == []


def test_a_write_waits_for_the_one_still_in_flight(env, it2):
    # a quick :q: the working write starts while the idle one has not landed, and must not land first
    landed = threading.Event()
    it2.gates["idle"] = landed
    first = threading.Thread(target=tab.main, args=(["idle"],), kwargs={"env": env})
    first.start()
    while not it2.calls:
        first.join(0.01)
    second = threading.Thread(target=tab.main, args=(["working"],), kwargs={"env": env})
    second.start()
    second.join(0.3)
    assert it2.statuses() == ["idle"]  # held by the lock while idle is in flight
    landed.set()
    first.join(5)
    second.join(5)
    assert it2.statuses() == ["idle", "working"]


def test_the_lock_lives_in_the_state_folder(env, it2, tmp_path):
    tab.main(["idle"], env=env)
    assert (tmp_path / "state" / "todonauta" / "tab.lock").is_file()


def test_a_lock_that_cannot_be_made_still_writes(env, it2, tmp_path):
    (tmp_path / "state").write_text("a file, not a folder")
    assert tab.main(["working"], env=env) == 0
    assert it2.statuses() == ["working"]


def test_tn_hands_tab_its_arguments(monkeypatch):
    seen = []
    monkeypatch.setattr(tab, "main", lambda argv: seen.append(argv) or 0)
    assert cli.main(["tab", "idle"]) == 0 and seen == [["idle"]]
