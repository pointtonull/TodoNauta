"""Built-in openers for `tn ask` (ADR-052): `tn ask --open auto LINE` runs LINE in a split of the terminal it was called
from and returns when that split is gone. Stdlib only.

It is what `tn ask --setup` writes into TN_ASK_SPLIT when the user gives no `--split`, so the opener contract (a command
that takes the line as its last argument and waits) stays the same for a built-in and a user's own helper.

- tmux (`$TMUX` set): `split-window -h` beside `$TMUX_PANE`, then wait until the pane is gone (a dead one, kept by
  `remain-on-exit`, is killed).
- iTerm2 (`$ITERM_SESSION_ID` set): AppleScript splits the calling session (found by the id after the colon, never the
  window in front) with the default profile, then waits until the line has run or the session is gone; a session the
  profile keeps open after its command ends is closed. It splits only when that session's tty is this process's or an
  ancestor's (`tn fausti`'s `ps` walk, ADR-046): an inherited id names a pane another terminal holds, and a process no
  terminal started has none, so both fail (exit 2), the second before AppleScript is asked anything. The session is
  found in one Apple event, and a look that a tab moved under (FaustiMode) is tried again (ITERM_SCRIPT, `iterm()`).
- Anything else, a headless session included, fails at once (exit 2), so `tn ask` exits 2 and Claude asks in its reply;
  the hook lets the dialog through when `usable()` says the built-in has no terminal here.

The line runs from a small script that first exports the caller's PATH, locale, XDG and TN_ASK_* variables: a new
iTerm2 session starts from the app's environment and a tmux pane from the server's, not from the caller's.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KINDS = ("auto", "tmux", "iterm2")
ITERM_ID = re.compile(r"^w\d+t\d+p\d+:([0-9A-Fa-f-]{36})$")
POLL = 0.25  # seconds between looks at the split
CHECK_EVERY = 4  # polls between AppleScript checks that the iTerm2 session still exists
PASS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "VISUAL", "EDITOR", "NVIM_APPNAME")
PASS_PREFIXES = ("TN_ASK_", "XDG_")
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

RETRIES = 5  # osascript runs for one look, when a tab moved under it (FaustiMode reorders tabs at any time)
MOVED = re.compile(r"\((-1719|-1728)\)\s*$")  # invalid index, no such object: what a tab moved meanwhile gives

# The session is found in one Apple event (`whose unique ID`), which iTerm2 answers on its main thread, so no tab can
# move during the lookup; a loop over windows, tabs and sessions asks again at each step and, while tabs move, failed
# (-1719) or missed the session ("gone"). What it returns is `session id X of tab N of window id W`: a later event on
# it finds X by id inside tab N, so a tab moved since fails (-1728), never another session (seen live), and `iterm()`
# runs the script again.
# The local lists are walked outside the tell block, where `contents` and `item` are AppleScript's, not iTerm2's.
ITERM_SCRIPT = """\
on run argv
  set mode to item 1 of argv
  set target to item 2 of argv
  tell application "iTerm2" to set found to (every session of every tab of every window whose unique ID is target)
  set s to missing value
  repeat with perWindow in found
    repeat with perTab in perWindow
      if (count of perTab) > 0 then set s to item 1 of perTab
    end repeat
  end repeat
  if s is missing value then return "gone"
  tell application "iTerm2"
    if mode is "split" then
      set here to tty of s
      if (items 4 thru -1 of argv) does not contain here then return "elsewhere " & here
      tell s to set made to (split vertically with default profile command (item 3 of argv))
      try
        return unique ID of made
      on error
        return "ended"
      end try
    else if mode is "close" then
      close s
      return "closed"
    end if
  end tell
  return "there"
end run"""


class OpenError(Exception):
    """The split cannot be opened here."""


def detect(env=os.environ) -> str | None:
    """The built-in that fits the terminal `env` comes from, or None."""
    if env.get("TMUX"):
        return "tmux"
    if ITERM_ID.match(env.get("ITERM_SESSION_ID", "")):
        return "iterm2"
    return None


def is_builtin(opener: str) -> bool:
    try:
        words = shlex.split(opener or "")
    except ValueError:
        return False
    return len(words) >= 3 and words[-3:-1] == ["ask", "--open"] and words[-1] in KINDS


def caller_ttys() -> list[str]:
    """The ttys of this process and its ancestors, nearest first (`tn fausti`'s walk, ADR-046)."""
    from todonauta import fausti  # here, not at the top: it imports asyncio, which the hook needs only for iTerm2

    return fausti.my_ttys()


def usable(opener: str, env=os.environ, ttys=None) -> bool:
    """False when `opener` is a built-in that has no terminal to split in `env` (a headless session, another
    terminal, an iTerm2 id inherited by a process no terminal started): the hook then lets the dialog through instead
    of sending Claude to a form that cannot open. Whether the id names this session's own pane is left to the split,
    which asks iTerm2. `ttys` stands in for `caller_ttys()`."""
    if not is_builtin(opener):
        return True
    kind, found = shlex.split(opener)[-1], detect(env)
    if found is None or kind not in ("auto", found):
        return False
    return found != "iterm2" or bool(caller_ttys() if ttys is None else ttys)


def script_text(line: str, env, ran: Path) -> str:
    """The script the split runs: the caller's variables, the line, then `ran` touched to say the line is over."""
    exports = [f"export {name}={shlex.quote(value)}\n" for name, value in sorted(env.items())
               if (name in PASS or name.startswith(PASS_PREFIXES)) and NAME.match(name)]
    return f"#!/bin/sh\n{''.join(exports)}{line}\n: > {shlex.quote(str(ran))}\n"


def run_tmux(command: str, ran: Path, env, run, sleep) -> int:
    target = ["-t", env["TMUX_PANE"]] if env.get("TMUX_PANE") else []
    made = run(["tmux", "split-window", "-h", "-P", "-F", "#{pane_id}", *target, command],
               capture_output=True, text=True, env=dict(env))
    pane = made.stdout.strip()
    if made.returncode != 0 or not pane:
        raise OpenError(f"tmux split-window failed: {made.stderr.strip() or made.returncode}")
    while True:
        listed = run(["tmux", "list-panes", "-a", "-F", "#{pane_id} #{pane_dead}"], capture_output=True, text=True,
                     env=dict(env))
        panes = dict(row.split(" ", 1) for row in listed.stdout.splitlines() if " " in row)
        if listed.returncode != 0 or pane not in panes:
            return 0
        if ran.exists() or panes[pane].strip() == "1":
            run(["tmux", "kill-pane", "-t", pane], capture_output=True, env=dict(env))
            return 0
        sleep(POLL)


def iterm(mode: str, target: str, *rest: str, env, run, sleep=time.sleep) -> str:
    """ITERM_SCRIPT's answer, tried again while a tab moved under it. A retried split cannot split twice: those errors
    come from finding the session, before `split` runs, and nothing after it can fail."""
    tries = 0
    while True:
        done = run(["osascript", "-e", ITERM_SCRIPT, mode, target, *rest], capture_output=True, text=True,
                   env=dict(env))
        if done.returncode == 0:
            return done.stdout.strip()
        tries += 1
        if tries >= RETRIES or not MOVED.search(done.stderr.strip()):
            raise OpenError(f"osascript ({mode}) failed: {done.stderr.strip() or done.returncode}")
        sleep(POLL)


def run_iterm2(command: str, ran: Path, env, run, sleep, ttys=None) -> int:
    found = ITERM_ID.match(env.get("ITERM_SESSION_ID", ""))
    if not found:
        raise OpenError("ITERM_SESSION_ID is not set: not called from an iTerm2 session")
    ttys = caller_ttys() if ttys is None else list(ttys)
    if not ttys:
        raise OpenError("no terminal started this command, so its $ITERM_SESSION_ID was inherited: "
                        "not splitting the pane it names")
    session = iterm("split", found.group(1), command, *ttys, env=env, run=run, sleep=sleep)
    if session.startswith("elsewhere "):
        raise OpenError(f"$ITERM_SESSION_ID names the pane on {session.removeprefix('elsewhere ')}, which did not "
                        "start this command (a stale id): not splitting it")
    if not session or session == "gone":
        raise OpenError("iTerm2 did not split: the calling session was not found")
    if session == "ended":
        return 0  # the line was over and its session closed before AppleScript could read the new session's id
    polls = 0
    while True:
        if ran.exists():
            try:
                iterm("close", session, env=env, run=run, sleep=sleep)  # "gone" already when the profile closes
            except OpenError:
                pass
            return 0
        polls += 1
        if polls % CHECK_EVERY == 0 and iterm("there", session, env=env, run=run, sleep=sleep) == "gone":
            return 0  # closed by hand before the line ended
        sleep(POLL)


def open_split(kind: str, line: str, env=os.environ, run=subprocess.run, sleep=time.sleep, ttys=None) -> int:
    """`tn ask --open KIND LINE`: 0 once the split is gone; 2 when it cannot be opened here. `ttys` stands in for
    `caller_ttys()`."""
    chosen = detect(env) if kind == "auto" else kind
    try:
        if chosen not in ("tmux", "iterm2"):
            raise OpenError("no terminal to split: the built-in openers know tmux and iTerm2 "
                            "(or give `tn ask --setup --split CMD` a helper of your own)")
        with tempfile.TemporaryDirectory(prefix="tn-ask-") as folder:
            script, ran = Path(folder) / "run.sh", Path(folder) / "ran"
            script.write_text(script_text(line, env, ran))
            # `/bin/sh <file>`: no quotes for iTerm2's own command parser, nothing for the user's shell to read
            command = f"/bin/sh {shlex.quote(str(script))}"
            if chosen == "tmux":
                return run_tmux(command, ran, env, run, sleep)
            return run_iterm2(command, ran, env, run, sleep, ttys)
    except (OpenError, OSError) as bad:
        print(f"tn ask --open {kind}: {bad}", file=sys.stderr)
        return 2
