"""`tn fausti`: FaustiMode's flag, the iTerm2 window variable `user.faustiMode` (ADR-036, ADR-046).

Stdlib only at import: the `iterm2` package (the `iterm2` extra) loads only when the command talks to iTerm2.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

VARIABLE = "user.faustiMode"
MODES = ("off", "manual", "auto")
DEFAULT = "off"
# What the second mode was called until 2026-12-09: a window flagged before the rename still carries it, so it reads as
# `manual` rather than going off when the watcher restarts.
LEGACY_MANUAL = "semi"
# How far `auto` reaches when a turn ends while the user is elsewhere, narrowest first (the user's scale): only the
# first three are built; `computer` and `universe` (a phone, Telegram, ...) are names kept for later.
SCOPES = ("window", "app", "desktop")
LATER_SCOPES = ("computer", "universe")
DEFAULT_SCOPE = "window"
SCOPE_KEY = "scope"
PAUSE_SECONDS = 3.0  # how long no key or click must have come before `app` or `desktop` raises a window
# How long no key or click must have come before `auto` takes the focus from a tab with no Claude Code session (a
# shell, nvim, output being read): longer than the raise's pause, since the user may be reading it with no key pressed.
SHELL_PAUSE_SECONDS = 30.0
# How long the command waits for iTerm2 to answer the websocket's close frame: it never does, and the default is 10 s.
CLOSE_TIMEOUT = 0.5
# How to add the iterm2 extra: a uv tool has its own environment, which pip does not reach.
INSTALL_HINT = "uv tool install 'todonauta[iterm2]' for a uv tool, pip install 'todonauta[iterm2]' otherwise"

DESCRIPTION = f"""\
FaustiMode keeps a window's tabs in two blocks, the tabs not working on the
left and the busy ones on the right, so the board that waits for a move comes
to you. The tabs with no Claude Code session (a shell, nvim) stay right of
both. It acts only on a window that carries its flag, the window variable
{VARIABLE}:

  off     the default: the tabs never move and the focus is yours
  manual  the tabs keep to their blocks and you walk them
  auto    as manual; once you send the tab you are in a message, the
          leftmost tab not working takes the focus, and while you are in a
          busy tab, a tab whose turn ends takes it

A window without the variable, or with any other value, reads as off and is
never touched. Bare, the command prints the mode of the window that holds this
pane; with MODE it sets it and prints what iTerm2 reads back.

When a turn ends while you are elsewhere, the scope says how far auto reaches
for you. It is one setting for every window, the "scope" key of
~/.config/todonauta/fausti.json ($XDG_CONFIG_HOME, when set, for ~/.config):

  window   the default: the tab is picked inside its window, nothing raised
  app      that window also comes in front of iTerm2's other windows, only
           while iTerm2 is the app in front
  desktop  that window and iTerm2 come in front of any other app

app and desktop wait until no key or click came for {PAUSE_SECONDS:g} s, so keys you are
typing do not land in the tab; they give up if you pick another tab or window,
go to another app or come back to iTerm2, or the tab starts working. --scope
prints the scope; --scope SCOPE sets it. Neither needs iTerm2.

This command only sets the flag. The tabs are moved by a watcher,
python -m todonauta.fausti_watch, run from a shell or by an iTerm2 AutoLaunch
script. While it runs, it offers a status bar component, FaustiMode (Settings >
Profiles > Session > Configure Status Bar), that shows the window's mode and
sets the next one on a click.

The pane is the one $ITERM_SESSION_ID names, and only when its tty is this
process's or an ancestor's: an inherited id would flag a window you did not
choose, so a mismatch fails instead of guessing.

Needs iTerm2's Python API (Settings > General > Magic > Enable Python API) and
the iterm2 package:

  uv tool install 'todonauta[iterm2]'   for a uv tool
  pip install 'todonauta[iterm2]'       otherwise

Exit status:
  0  done
  1  iTerm2 could not be reached or did not answer, or the scope could not be
     written
  2  not run from an iTerm2 pane, or a wrong MODE or SCOPE"""


class FaustiError(Exception):
    """What went wrong, worded for the user; the command prints it and exits 1."""


def mode_of(value) -> str:
    """The mode a window is in, from its variable's value: anything that is not one of MODES, unset included, is off,
    but the old name of `manual` (`LEGACY_MANUAL`), which reads as `manual`.

    Every reader of the flag goes through this, so a window nobody flagged is never touched.
    """
    if value == LEGACY_MANUAL:
        return "manual"
    return value if value in MODES else DEFAULT


def config_path(environ=None) -> Path:
    """FaustiMode's settings file: `$XDG_CONFIG_HOME/todonauta/fausti.json`, `~/.config` when that is unset."""
    environ = os.environ if environ is None else environ
    return Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "todonauta" / "fausti.json"


def read_settings(path: Path) -> dict:
    """The settings file as a dict: {} when it is missing; ValueError when it is not a JSON object."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(text)  # a JSONDecodeError is a ValueError
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def read_scope(path: Path) -> tuple[str, str | None]:
    """(the scope, what was wrong with the file or None). Anything that is not a built scope reads as the default,
    case aside, so a file nobody wrote, or wrote wrong, never raises a window."""
    try:
        value = read_settings(path).get(SCOPE_KEY, DEFAULT_SCOPE)
    except (OSError, ValueError) as error:
        return DEFAULT_SCOPE, f"{path}: {error}; read as {DEFAULT_SCOPE}"
    scope = value.lower() if isinstance(value, str) else value
    if scope in SCOPES:
        return scope, None
    built = "not built yet" if scope in LATER_SCOPES else "no scope"
    return DEFAULT_SCOPE, f"{path}: scope {value!r} is {built}; read as {DEFAULT_SCOPE}"


def write_scope(path: Path, scope: str) -> None:
    """Set the scope in the settings file, its other keys kept; written whole or not at all."""
    data = read_settings(path)
    data[SCOPE_KEY] = scope
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as out:
        json.dump(data, out, indent=2)
        out.write("\n")
    os.replace(out.name, path)


def scope_command(value: str, environ) -> int:
    """`tn fausti --scope [SCOPE]`: print the scope, or set it first; no iTerm2 needed."""
    path = config_path(environ)
    if value:
        scope = value.lower()
        if scope not in SCOPES:
            later = " (not built yet)" if scope in LATER_SCOPES else ""
            print(f"tn fausti: no scope {value!r}{later}: {', '.join(SCOPES)}", file=sys.stderr)
            return 2
        try:
            write_scope(path, scope)
        except (OSError, ValueError) as error:
            print(f"tn fausti: cannot write {path}: {error}", file=sys.stderr)
            return 1
    scope, problem = read_scope(path)
    if problem:
        print(f"tn fausti: {problem}", file=sys.stderr)
    print(scope)
    return 0


def session_id_from_env(environ) -> str | None:
    """The pane's unique id from $ITERM_SESSION_ID (`w0t1p0:<id>`), or None outside iTerm2."""
    value = environ.get("ITERM_SESSION_ID", "")
    return value.rpartition(":")[2] or None


def parse_ps(text: str) -> dict[int, tuple[int, str]]:
    """`ps -ax -o pid=,ppid=,tty=` as {pid: (ppid, tty)}."""
    table = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2])
    return table


def ancestor_ttys(pid: int, table: dict[int, tuple[int, str]]) -> list[str]:
    """The distinct /dev/ttys of `pid` and its ancestors, nearest first.

    Walking up matters: the command's own stdio may be pipes, and a Claude Code tool runs it with no terminal of its own,
    under the `claude` process that has the pane's tty.
    """
    ttys = []
    seen = set()
    while pid > 1 and pid in table and pid not in seen:
        seen.add(pid)
        pid, tty = table[pid]
        if tty not in ("??", "-") and f"/dev/{tty}" not in ttys:
            ttys.append(f"/dev/{tty}")
    return ttys


def my_ttys() -> list[str]:
    done = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,tty="], capture_output=True, text=True, check=False)
    return ancestor_ttys(os.getpid(), parse_ps(done.stdout))


async def async_find_window(app, session_id: str, ttys: list[str]):
    """The window that holds the pane `session_id`, when that pane is this process's own; else FaustiError."""
    session = app.get_session_by_id(session_id)
    if session is None:
        raise FaustiError(f"iTerm2 has no pane {session_id} ($ITERM_SESSION_ID): run tn fausti from the window's own pane")
    tty = await session.async_get_variable("tty")
    if tty not in ttys:
        raise FaustiError(f"$ITERM_SESSION_ID names the pane on {tty}, which did not start this command: "
                          "run tn fausti from the window's own pane")
    window, _tab = app.get_window_and_tab_for_session(session)
    if window is None:
        raise FaustiError(f"the pane {session_id} is in no terminal window")
    return window


async def async_apply(app, session_id: str, ttys: list[str], mode: str | None) -> str:
    """Set the flag of the caller's window to `mode` (None reads it only) and return the mode iTerm2 reads back."""
    window = await async_find_window(app, session_id, ttys)
    if mode is not None:
        await window.async_set_variable(VARIABLE, mode)
    return mode_of(await window.async_get_variable(VARIABLE))


def talk(session_id: str, ttys: list[str], mode: str | None) -> str:
    """Connect to iTerm2, apply, and return the window's mode; FaustiError for anything that went wrong."""
    try:
        import iterm2
    except ImportError:
        raise FaustiError(f"tn fausti needs the iterm2 package: {INSTALL_HINT}") from None

    async def run(connection):
        # iterm2 prints a traceback and exits when this coroutine raises, so it returns the error instead.
        websocket = getattr(connection, "websocket", None)
        if websocket is not None and hasattr(websocket, "close_timeout"):
            websocket.close_timeout = CLOSE_TIMEOUT
        try:
            return await async_apply(await iterm2.async_get_app(connection), session_id, ttys, mode)
        except FaustiError as error:
            return error
        except Exception as error:  # an RPC refused or an API that changed: one line, not iterm2's traceback
            return FaustiError(f"iTerm2 did not answer as expected: {type(error).__name__}: {error}")

    asyncio.set_event_loop(asyncio.new_event_loop())  # iterm2 asks for the current loop, which 3.14 no longer makes
    try:
        result = iterm2.Connection().run_until_complete(run, False)
    except (ConnectionError, OSError) as error:
        raise FaustiError(f"cannot reach iTerm2's Python API (Settings > General > Magic > Enable Python API): {error}") from None
    except Exception as error:  # a 401 from the websocket is the usual one: the API refused this process's cookie
        raise FaustiError(f"iTerm2 refused the API: {type(error).__name__}: {error}") from None
    if isinstance(result, FaustiError):
        raise result
    if not isinstance(result, str):  # an iterm2 release whose run does not hand the coroutine's value back
        raise FaustiError(f"iTerm2's library returned {result!r}, not the mode")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tn fausti", description=DESCRIPTION,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", choices=MODES, metavar="MODE",
                        help=f"{', '.join(MODES[:-1])} or {MODES[-1]}: set the window's mode; bare, print it")
    parser.add_argument("--scope", nargs="?", const="", metavar="SCOPE",
                        help=f"{', '.join(SCOPES[:-1])} or {SCOPES[-1]}: set how far auto reaches; bare, print it")
    return parser


def main(argv=None, environ=None) -> int:
    args = build_parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    if args.scope is not None:
        code = scope_command(args.scope, environ)
        if code or args.mode is None:
            return code
    session_id = session_id_from_env(environ)
    if session_id is None:
        # Before connecting: iterm2 asks for its cookie through AppleScript, which would start iTerm2 if it is not running.
        print("tn fausti: $ITERM_SESSION_ID is not set: run it from a pane of the iTerm2 window", file=sys.stderr)
        return 2
    try:
        mode = talk(session_id, my_ttys(), args.mode)
    except FaustiError as error:
        print(f"tn fausti: {error}", file=sys.stderr)
        return 1
    print(mode)
    return 0
