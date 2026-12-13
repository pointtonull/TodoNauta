"""`tn fausti`: FaustiMode's flag, the window variable `user.faustiMode` (ADR-046)."""

import asyncio
import json
import subprocess
import sys

import pytest

from todonauta import fausti
from todonauta.cli import main as tn_main
from todonauta.fausti import FaustiError, mode_of


# ---- the rule every reader goes through: a window nobody flagged is off and never touched ---------------------------


@pytest.mark.parametrize("mode", ["off", "manual", "auto"])
def test_the_three_modes_read_as_themselves(mode):
    assert mode_of(mode) == mode


@pytest.mark.parametrize("value", [None, "", "Semi", "on", " auto", 1, True, ["auto"]])
def test_an_unset_or_unknown_value_reads_as_off(value):
    assert mode_of(value) == "off"


def test_the_old_name_of_manual_still_reads_as_manual_so_a_window_flagged_before_the_rename_is_not_switched_off():
    assert fausti.LEGACY_MANUAL == "semi" and "semi" not in fausti.MODES
    assert mode_of("semi") == "manual"


def test_the_help_names_manual_and_no_longer_semi(capsys):
    with pytest.raises(SystemExit) as stop:
        fausti.main(["--help"], environ={})
    assert stop.value.code == 0
    out = capsys.readouterr().out
    assert "  manual  the tabs keep to their blocks" in out and "semi" not in out
    with pytest.raises(SystemExit) as stop:
        fausti.main(["semi"], environ={})
    assert stop.value.code == 2, "the old name is no mode to set, only one to read"


def test_off_is_the_default_and_the_first_mode():
    assert fausti.DEFAULT == fausti.MODES[0] == "off"


# ---- which pane called -----------------------------------------------------------------------------------------------


def test_the_session_id_is_the_part_after_the_colon():
    assert fausti.session_id_from_env({"ITERM_SESSION_ID": "w0t3p0:ABC-123"}) == "ABC-123"


@pytest.mark.parametrize("environ", [{}, {"ITERM_SESSION_ID": ""}, {"ITERM_SESSION_ID": "w0t3p0:"}])
def test_no_session_id_outside_iterm2(environ):
    assert fausti.session_id_from_env(environ) is None


PS = """\
    1     0 ??
  500     1 ??
  600   500 ttys004
  700   600 ttys004
  800   700 ??
  900   800 ttys011
  950   900 -
garbage line
"""


def test_the_ttys_are_walked_up_from_the_process_nearest_first_without_repeats():
    assert fausti.ancestor_ttys(950, fausti.parse_ps(PS)) == ["/dev/ttys011", "/dev/ttys004"]


def test_a_process_ps_does_not_list_has_no_ttys():
    assert fausti.ancestor_ttys(4242, fausti.parse_ps(PS)) == []


def test_a_parent_loop_in_ps_output_ends_the_walk():
    assert fausti.ancestor_ttys(10, {10: (11, "ttys001"), 11: (10, "ttys002")}) == ["/dev/ttys001", "/dev/ttys002"]


def test_this_process_has_a_tty_list_from_the_real_ps():
    # Under pytest there may be no terminal at all, so only the shape is checked.
    ttys = fausti.my_ttys()
    assert all(tty.startswith("/dev/") for tty in ttys)


# ---- the window, with a fake iTerm2 -------------------------------------------------------------------------------------


class FakeWindow:
    def __init__(self, variables=None):
        self.variables = dict(variables or {})
        self.sets = []

    async def async_get_variable(self, name):
        return self.variables.get(name)

    async def async_set_variable(self, name, value):
        self.sets.append((name, value))
        self.variables[name] = value


class FakeSession:
    def __init__(self, tty):
        self.tty = tty

    async def async_get_variable(self, name):
        assert name == "tty"
        return self.tty


class FakeApp:
    """Two windows; the pane SESSION is on /dev/ttys004 in the first."""

    def __init__(self, window=None):
        self.window = window or FakeWindow()
        self.other = FakeWindow()
        self.sessions = {"SESSION": FakeSession("/dev/ttys004"), "STRAY": FakeSession("/dev/ttys009")}

    def get_session_by_id(self, session_id):
        return self.sessions.get(session_id)

    def get_window_and_tab_for_session(self, session):
        if session is self.sessions["SESSION"]:
            return self.window, object()
        if session is self.sessions["STRAY"]:
            return self.other, object()
        return None, None


def apply(app, mode=None, session_id="SESSION", ttys=("/dev/ttys011", "/dev/ttys004")):
    return asyncio.run(fausti.async_apply(app, session_id, list(ttys), mode))


def test_bare_reads_an_unflagged_window_as_off_and_writes_nothing():
    app = FakeApp()
    assert apply(app) == "off"
    assert app.window.sets == [] and app.other.sets == []


def test_bare_reads_the_flag():
    assert apply(FakeApp(FakeWindow({"user.faustiMode": "auto"}))) == "auto"


def test_bare_reads_a_stray_value_as_off_and_leaves_it():
    app = FakeApp(FakeWindow({"user.faustiMode": "maybe"}))
    assert apply(app) == "off"
    assert app.window.sets == []


@pytest.mark.parametrize("mode", ["off", "manual", "auto"])
def test_a_mode_is_written_to_the_callers_window_only_and_read_back(mode):
    app = FakeApp()
    assert apply(app, mode) == mode
    assert app.window.sets == [("user.faustiMode", mode)]
    assert app.other.sets == []


def test_a_write_that_does_not_stick_reports_what_iterm2_reads_back():
    class DeafWindow(FakeWindow):
        async def async_set_variable(self, name, value):
            self.sets.append((name, value))

    app = FakeApp(DeafWindow())
    assert apply(app, "manual") == "off"


def test_an_unknown_pane_fails():
    with pytest.raises(FaustiError, match="no pane NOPE"):
        apply(FakeApp(), "manual", session_id="NOPE")


def test_a_stale_session_id_from_another_pane_fails_and_touches_no_window():
    # $ITERM_SESSION_ID inherited from another pane: its tty is not this process's.
    app = FakeApp()
    with pytest.raises(FaustiError, match="ttys009, which did not start this command"):
        apply(app, "auto", session_id="STRAY")
    assert app.window.sets == [] and app.other.sets == []


def test_no_tty_to_check_against_fails_rather_than_guessing():
    app = FakeApp()
    with pytest.raises(FaustiError, match="did not start this command"):
        apply(app, "auto", ttys=())
    assert app.window.sets == []


def test_a_pane_in_no_window_fails():
    app = FakeApp()
    app.get_window_and_tab_for_session = lambda session: (None, None)  # the pane is known, its tab in no terminal window
    with pytest.raises(FaustiError, match="in no terminal window"):
        apply(app, "manual")


# ---- talking to iTerm2: the library's run is replaced, the coroutine is the real one -------------------------------


class FakeWebsocket:
    close_timeout = 10


class FakeConnection:
    """Stands for iterm2.Connection: run_until_complete runs the coroutine on a websocket and returns its value."""

    app: "FakeApp | None" = None
    raises: "BaseException | None" = None
    websocket: "FakeWebsocket | None" = None

    def run_until_complete(self, coro, retry, debug=False):
        if FakeConnection.raises is not None:
            raise FakeConnection.raises
        FakeConnection.websocket = FakeWebsocket()
        self.websocket = FakeConnection.websocket
        return asyncio.get_event_loop().run_until_complete(coro(self))


class FakeIterm2:
    Connection = FakeConnection

    @staticmethod
    async def async_get_app(connection):
        return FakeConnection.app


@pytest.fixture
def fake_iterm2(monkeypatch):
    FakeConnection.app = FakeApp()
    FakeConnection.raises = None
    monkeypatch.setitem(sys.modules, "iterm2", FakeIterm2)
    return FakeConnection


def test_talk_returns_the_mode_and_shortens_the_close_wait(fake_iterm2):
    assert fausti.talk("SESSION", ["/dev/ttys004"], "manual") == "manual"
    assert fake_iterm2.app.window.variables == {"user.faustiMode": "manual"}
    assert fake_iterm2.websocket.close_timeout == fausti.CLOSE_TIMEOUT


def test_talk_hands_a_lookup_error_back_instead_of_raising_inside_the_library(fake_iterm2):
    with pytest.raises(FaustiError, match="no pane NOPE"):
        fausti.talk("NOPE", ["/dev/ttys004"], "manual")


def test_talk_words_an_unexpected_rpc_error_in_one_line(fake_iterm2):
    class Refusing(FakeWindow):
        async def async_set_variable(self, name, value):
            raise RuntimeError("INVALID_NAME")

    fake_iterm2.app = FakeApp(Refusing())
    with pytest.raises(FaustiError, match="did not answer as expected: RuntimeError: INVALID_NAME"):
        fausti.talk("SESSION", ["/dev/ttys004"], "manual")


def test_talk_says_how_to_turn_the_api_on_when_iterm2_refuses_the_connection(fake_iterm2):
    fake_iterm2.raises = ConnectionRefusedError(61, "Connection refused")
    with pytest.raises(FaustiError, match="Enable Python API"):
        fausti.talk("SESSION", ["/dev/ttys004"], None)


def test_talk_reports_an_authentication_refusal(fake_iterm2):
    fake_iterm2.raises = RuntimeError("server rejected WebSocket connection: HTTP 401")
    with pytest.raises(FaustiError, match="refused the API: RuntimeError: .*401"):
        fausti.talk("SESSION", ["/dev/ttys004"], None)


def test_talk_without_the_library_says_which_extra_to_install_for_uv_and_pip(monkeypatch):
    monkeypatch.setitem(sys.modules, "iterm2", None)  # makes `import iterm2` raise ImportError
    with pytest.raises(FaustiError) as error:
        fausti.talk("SESSION", ["/dev/ttys004"], None)
    assert "uv tool install 'todonauta[iterm2]'" in str(error.value)
    assert "pip install 'todonauta[iterm2]'" in str(error.value)


def test_the_help_says_how_to_install_the_extra_for_uv_and_pip(capsys):
    with pytest.raises(SystemExit):
        fausti.main(["--help"], environ={})
    out = capsys.readouterr().out
    assert "uv tool install 'todonauta[iterm2]'" in out and "pip install 'todonauta[iterm2]'" in out


# ---- the command ------------------------------------------------------------------------------------------------------


def test_outside_iterm2_it_exits_2_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr(fausti, "talk", lambda *a: pytest.fail("connected outside iTerm2"))
    assert fausti.main(["manual"], environ={}) == 2
    assert "ITERM_SESSION_ID is not set" in capsys.readouterr().err


def test_it_prints_the_mode_and_exits_0(monkeypatch, capsys):
    monkeypatch.setattr(fausti, "my_ttys", lambda: ["/dev/ttys004"])
    monkeypatch.setattr(fausti, "talk", lambda session_id, ttys, mode: f"{mode or 'off'}")
    assert fausti.main(["auto"], environ={"ITERM_SESSION_ID": "w0t0p0:SESSION"}) == 0
    assert capsys.readouterr().out == "auto\n"


def test_an_error_is_one_line_on_stderr_and_exit_1(monkeypatch, capsys):
    def refuse(*args):
        raise FaustiError("iTerm2 refused the API: 401")

    monkeypatch.setattr(fausti, "talk", refuse)
    assert fausti.main([], environ={"ITERM_SESSION_ID": "w0t0p0:SESSION"}) == 1
    assert capsys.readouterr() == ("", "tn fausti: iTerm2 refused the API: 401\n")


def test_a_wrong_mode_is_refused_by_the_parser(capsys):
    with pytest.raises(SystemExit) as stop:
        fausti.main(["on"], environ={"ITERM_SESSION_ID": "w0t0p0:SESSION"})
    assert stop.value.code == 2
    assert "invalid choice: 'on'" in capsys.readouterr().err


def test_tn_routes_fausti_and_its_help_names_the_variable(capsys):
    with pytest.raises(SystemExit) as stop:
        tn_main(["fausti", "--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: tn fausti ") and "user.faustiMode" in out


def test_the_help_of_tn_lists_fausti():
    done = subprocess.run([sys.executable, "-m", "todonauta", "--help"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)
    assert " fausti " in done.stdout


def test_importing_the_module_does_not_load_iterm2():
    done = subprocess.run([sys.executable, "-c", "import sys, todonauta.fausti; print('iterm2' in sys.modules)"],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout == "False\n", done.stderr


# ---- the fakes stand for calls the real library has ----------------------------------------------------------------


def test_every_call_the_fakes_stand_for_exists_in_iterm2():
    iterm2 = pytest.importorskip("iterm2")
    assert callable(iterm2.async_get_app)
    assert callable(iterm2.Connection.run_until_complete)
    for cls, names in ((iterm2.App, ("get_session_by_id", "get_window_and_tab_for_session")),
                       (iterm2.Session, ("async_get_variable",)),
                       (iterm2.Window, ("async_get_variable", "async_set_variable"))):
        for name in names:
            assert callable(getattr(cls, name)), f"{cls.__name__}.{name}"


# ---- the scope: how far `auto` reaches when a turn ends while the user is elsewhere --------------------------------


def settings(tmp_path):
    return fausti.config_path({"XDG_CONFIG_HOME": str(tmp_path)})


def test_the_settings_file_is_under_xdg_config_home_or_dot_config(monkeypatch, tmp_path):
    assert settings(tmp_path) == tmp_path / "todonauta" / "fausti.json"
    monkeypatch.setenv("HOME", str(tmp_path))
    assert fausti.config_path({}) == tmp_path / ".config" / "todonauta" / "fausti.json"


def test_window_is_the_default_and_the_narrowest_scope():
    assert fausti.DEFAULT_SCOPE == fausti.SCOPES[0] == "window"
    assert fausti.SCOPES + fausti.LATER_SCOPES == ("window", "app", "desktop", "computer", "universe")


def test_no_file_reads_as_window_with_nothing_wrong(tmp_path):
    assert fausti.read_scope(tmp_path / "none.json") == ("window", None)


@pytest.mark.parametrize("value", ["app", "App", "DESKTOP", "window"])
def test_a_built_scope_reads_as_itself_case_aside(tmp_path, value):
    path = tmp_path / "fausti.json"
    path.write_text(f'{{"scope": "{value}", "other": 1}}')
    assert fausti.read_scope(path) == (value.lower(), None)


@pytest.mark.parametrize(("text", "wrong"), [
    ('{"scope": "universe"}', "scope 'universe' is not built yet; read as window"),
    ('{"scope": "computer"}', "scope 'computer' is not built yet; read as window"),
    ('{"scope": "everywhere"}', "scope 'everywhere' is no scope; read as window"),
    ('{"scope": 3}', "scope 3 is no scope; read as window"),
    ('["app"]', "not a JSON object; read as window"),
    ("{scope: app", "read as window"),
])
def test_anything_else_reads_as_window_and_says_what_was_wrong(tmp_path, text, wrong):
    path = tmp_path / "fausti.json"
    path.write_text(text)
    scope, problem = fausti.read_scope(path)
    assert scope == "window"
    assert problem.startswith(f"{path}: ") and problem.endswith(wrong)


def test_writing_the_scope_keeps_the_other_keys_and_leaves_no_temporary_file(tmp_path):
    path = settings(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"other": [1, 2], "scope": "desktop"}')
    fausti.write_scope(path, "app")
    assert json.loads(path.read_text()) == {"other": [1, 2], "scope": "app"}
    assert [p.name for p in path.parent.iterdir()] == ["fausti.json"]


def test_scope_sets_and_prints_it_without_iterm2(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fausti, "talk", lambda *a: pytest.fail("talked to iTerm2"))
    environ = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert fausti.main(["--scope"], environ=environ) == 0
    assert capsys.readouterr() == ("window\n", "")
    assert not settings(tmp_path).exists(), "printing writes nothing"
    assert fausti.main(["--scope", "App"], environ=environ) == 0
    assert capsys.readouterr() == ("app\n", "")
    assert json.loads(settings(tmp_path).read_text()) == {"scope": "app"}
    assert fausti.main(["--scope"], environ=environ) == 0
    assert capsys.readouterr().out == "app\n"


@pytest.mark.parametrize(("value", "said"), [("universe", " (not built yet)"), ("everywhere", "")])
def test_scope_refuses_one_that_is_not_built_and_writes_nothing(tmp_path, capsys, value, said):
    assert fausti.main(["--scope", value], environ={"XDG_CONFIG_HOME": str(tmp_path)}) == 2
    assert capsys.readouterr() == ("", f"tn fausti: no scope '{value}'{said}: window, app, desktop\n")
    assert not settings(tmp_path).exists()


def test_scope_prints_what_was_wrong_with_the_file(tmp_path, capsys):
    path = settings(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"scope": "universe"}')
    assert fausti.main(["--scope"], environ={"XDG_CONFIG_HOME": str(tmp_path)}) == 0
    out, err = capsys.readouterr()
    assert out == "window\n" and "not built yet" in err


def test_scope_with_a_mode_sets_both(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fausti, "my_ttys", lambda: ["/dev/ttys004"])
    monkeypatch.setattr(fausti, "talk", lambda session_id, ttys, mode: mode)
    environ = {"XDG_CONFIG_HOME": str(tmp_path), "ITERM_SESSION_ID": "w0t0p0:SESSION"}
    assert fausti.main(["--scope", "desktop", "auto"], environ=environ) == 0
    assert capsys.readouterr().out == "desktop\nauto\n"
