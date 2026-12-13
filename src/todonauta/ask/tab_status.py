"""While `tn ask`'s form is open, the calling Claude session's iTerm2 tab reads Idle, and Working again once the form
closes (ADR-040, amended 2026-12-08). Stdlib only.

Claude Code is mid-turn the whole time the form is open: it waits on the `tn ask` call, so iTerm2's own hooks
(`it2 handle-agent-hook`) leave the tab on working while the move is the user's. The two writes copy those hooks'
own: the same palette, and the working one ends the way theirs does (`--expires-on progress-end`, back to idle), so a
turn cancelled after the form does not stay on working.

It happens only under Claude Code (`CLAUDECODE`) in an iTerm2 session (`ITERM_SESSION_ID`), and the session is named by
its id, never "the active one" (that is the form's split, or another tab). `ITERM2_COOKIE` is left out of it2's
environment: a pane opened while iTerm2's SetCookie setting was on holds a spent single-use cookie, and it2 then fails
without a word. A write never holds up or fails the form: errors are swallowed, the idle write runs beside the form,
and it is ended before the working one starts if it has not landed by then, so it cannot land last.

`tn tab` (`todonauta.tab`, ADR-051 amended 2026-12-08) writes the same palette from the shell function, with no Claude
Code behind it: `command(env, claude=False)`, and `WORKING_PLAIN`, a working status that no turn ends.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager

from todonauta.ask.openers import ITERM_ID

BUNDLED = "/Applications/iTerm.app/Contents/Resources/utilities/it2"  # where iTerm2 ships it, when it is not on PATH
IDLE_DOT, IDLE_TEXT, WORKING_COLOR = "#00d75f", "#888888", "#ff9500"  # iTerm2's palette for its agent hooks
IDLE = ("--status", "idle", "--dot-color", IDLE_DOT, "--text-color", IDLE_TEXT, "--detail", "")
# Working with no turn behind it: `tn tab working`, which the shell function writes when the user leaves a project
WORKING_PLAIN = ("--status", "working", "--dot-color", WORKING_COLOR, "--text-color", WORKING_COLOR, "--detail", "")
WORKING = (*WORKING_PLAIN, "--turn-open", "true", "--expires-on", "progress-end", "--then-status", "idle",
           "--then-dot-color", IDLE_DOT, "--then-text-color", IDLE_TEXT, "--then-detail", "")
LAND = 3.0  # seconds a write gets before it is given up (one takes about 1 s; iTerm2 has stalled for 15 s under load)
spawn = subprocess.Popen  # what starts a write; the tests put a fake here


def it2(env) -> str | None:
    found = shutil.which("it2", path=env.get("PATH"))
    if found:
        return found
    return BUNDLED if os.access(BUNDLED, os.X_OK) else None


def command(env, claude: bool = True) -> list[str] | None:
    """`it2 session set-status --session ID`, or None when there is no iTerm2 session to mark, or (`claude`, the
    form's case) it does not run Claude Code."""
    found = ITERM_ID.match(env.get("ITERM_SESSION_ID", ""))
    if (claude and not env.get("CLAUDECODE")) or not found:
        return None
    program = it2(env)
    return [program, "session", "set-status", "--session", found.group(1)] if program else None


def child_env(env) -> dict[str, str]:
    """it2's environment: the caller's without `ITERM2_COOKIE`, since a spent one fails it2 without a word."""
    return {name: value for name, value in env.items() if name != "ITERM2_COOKIE"}


def start(argv: list[str], env):
    try:
        return spawn(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    except OSError:
        return None


def settle(proc, seconds: float = LAND) -> None:
    """Wait up to `seconds` for a write, and end it if it has not landed by then."""
    if proc is None:
        return
    try:
        proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            pass


@contextmanager
def waiting_on_user(env=os.environ):
    """The tab reads idle while the block runs and working after it, however the block ends."""
    base = command(env)
    if base is None:
        yield
        return
    child = child_env(env)
    idle = start([*base, *IDLE], child)
    try:
        yield
    finally:
        settle(idle)
        settle(start([*base, *WORKING], child))
