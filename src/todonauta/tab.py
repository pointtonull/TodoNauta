"""`tn tab idle|working`: set this pane's iTerm2 tab status, the one iTerm2's agent hooks set for Claude Code (ADR-051,
amended 2026-12-08).

The shell function runs it (`tn.zsh`, and the author's `proj()`): idle once it has opened a project, since the move is
the user's, and working once the user has left it. The writer is the form's (`todonauta.ask.tab_status`, ADR-040): the
same palette, the session named by its id, no `ITERM2_COOKIE`, a write given up after a few seconds. Working is a plain
status here: no Claude turn is open, so nothing would end one that expires.

The function starts it in the background, so the editor never waits on iTerm2. A lock keeps the writes in the order
they started: the working write after a quick `:q` waits for the idle write still in flight instead of landing before
it. Outside iTerm2, or with no it2, it writes nothing and exits 0.
"""

from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path

from todonauta.ask import tab_status

STATES = {"idle": tab_status.IDLE, "working": tab_status.WORKING_PLAIN}

DESCRIPTION = """\
Set this iTerm2 tab's status, the dot iTerm2 shows for a coding agent, to idle
or working. tn's shell function runs it: idle once it has opened a project,
working once you leave the project. Outside iTerm2, or without iTerm2's it2
tool, it does nothing.
"""


def build_parser():
    parser = argparse.ArgumentParser(prog="tn tab", description=DESCRIPTION,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("status", choices=tuple(STATES), help="the status to show")
    return parser


def lock_path(env) -> Path:
    return Path(env.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "todonauta" / "tab.lock"


def main(argv=None, env=None) -> int:
    env = os.environ if env is None else env
    args = build_parser().parse_args(argv)
    base = tab_status.command(env, claude=False)
    if base is None:
        return 0
    try:
        path = lock_path(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(path, "a")
    except OSError:
        lock = None  # no lock, no order: the write still goes
    try:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes; a holder waits at most for its own write
        tab_status.settle(tab_status.start([*base, *STATES[args.status]], tab_status.child_env(env)))
    finally:
        if lock is not None:
            lock.close()
    return 0
