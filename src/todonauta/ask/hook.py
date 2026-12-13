"""PreToolUse hook for `AskUserQuestion`: send the questions to the response form instead (ADR-013, ADR-040). Stdlib only.

It denies the dialog and tells Claude to run `tn ask <file>`, with the call's questions already saved in that file. It
denies rather than answers because the dialog takes one label per question: the form's order and notes would have
nowhere to go.

It lets the dialog through (no output, exit 0) when the form would not work or someone else answers:
  - the tool is not AskUserQuestion, or the call has no questions it can render;
  - `TN_ASK=off` in the environment of Claude Code (the user's switch);
  - no way to show the form: `TN_ASK_SPLIT` is unset, or it is the built-in opener and this session runs in no tmux
    or iTerm2 (a headless one). A user's own opener is set in every session, headless ones
    too, since `tn ask --setup` writes it into the settings: `tn ask` itself then refuses while the user is away;
  - the user has been away from the keyboard for `TN_ASK_AWAY_AFTER` seconds (default 300, `inf` never): a
    PermissionRequest hook may be answering the dialog on a phone, and a form on an empty screen would block it;
  - anything goes wrong in the hook: it never breaks a tool call (the traceback goes to `hook.log` in the state dir).

`tn ask --setup` registers it (ADR-052): an entry of its own in Claude Code's settings.json, under PreToolUse, with the
matcher "AskUserQuestion" and the command `<path to tn> ask --hook`. The deny names that same path for Claude to run,
not `tn`, which on PATH can be another program. Each call it judges is logged, one line with the reason, in `hook.log`
in the state dir, so a dialog that showed up when a form was expected can be explained.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import traceback

from todonauta.ask import form as formlib
from todonauta.ask import openers, session

TOOL = "AskUserQuestion"
AWAY_AFTER = 300.0

REASON = """Decisions for the user go through a response form, not this dialog (TodoNauta ADR-013): in the form the user can mark, \
rank and add notes; the dialog only takes one label per question.

Your questions are saved in {questions} (edit it first if they need rewording). Run, in the foreground, with the Bash \
timeout at its maximum (600000):

    {tn} ask {questions}

It opens the form in a split next to this session, waits until the user is done and prints their answers as JSON: use them as \
the answer to your questions (`ranking` is their preference, top first; a question marked `unmarked` is yours to decide: \
say what you took, and take no irreversible action on it). Exit 1 means the user cancelled: stop and ask again. Exit 2 or 3 \
means the form could not be shown or fixed: ask the user in your reply instead. If the Bash call reaches its timeout, \
Claude Code moves it to the background and notifies you when it ends: wait for that notification and read its exit code \
and JSON as above. Meanwhile do not run `tn ask` again (it would open a second form) and do not ask these questions in \
your reply. This call was not wrong: it was only sent to the form."""


def idle_seconds() -> float | None:
    """Seconds since the last keyboard or mouse input (macOS), or None when the system cannot tell."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True,
                             timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
    return int(found.group(1)) / 1e9 if found else None


def away_after(env) -> float:
    try:
        return float(env.get("TN_ASK_AWAY_AFTER", AWAY_AFTER))
    except ValueError:
        return AWAY_AFTER


def judge(event: dict, env=os.environ, own=None, idle=None) -> tuple[dict | None, str]:
    """(the PreToolUse output that sends the call to the form, or None to let it through; why, in a few words).

    `own` is the command that runs this tn (`session.own_command()`): the deny tells Claude to run it."""
    idle = idle or idle_seconds  # looked up now, so a test can replace it
    if event.get("tool_name") != TOOL:
        return None, f"through: not {TOOL}"
    if env.get("TN_ASK") == "off":
        return None, "through: TN_ASK=off"
    if not env.get("TN_ASK_SPLIT"):
        return None, "through: TN_ASK_SPLIT is not set in Claude Code's environment"
    if not openers.usable(env["TN_ASK_SPLIT"], env):
        return None, ("through: the built-in opener has no terminal here (no $TMUX or iTerm2 $ITERM_SESSION_ID, "
                      "or an inherited one: no ancestor has a tty)")
    spec = event.get("tool_input")
    try:
        formlib.check_spec(spec)
    except formlib.FormError as bad:
        return None, f"through: the questions cannot be rendered ({'; '.join(bad.errors)[:200]})"
    seconds = idle()
    if seconds is not None and seconds >= away_after(env):
        return None, f"through: the user is away (idle {seconds:.0f} s, TN_ASK_AWAY_AFTER {away_after(env):g})"
    directory = session.state_dir(env)
    stem = session.new_stem(directory)
    questions = stem.with_suffix(".json")
    questions.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
    session.prune(directory)
    reason = REASON.format(tn=own or session.own_command(), questions=shlex.quote(str(questions)))
    return ({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                    "permissionDecisionReason": reason}}, f"denied: sent to the form, {questions}")


def decide(event: dict, env=os.environ, own=None, idle=None) -> dict | None:
    """The PreToolUse output that sends the call to the form, or None to let it through."""
    return judge(event, env, own, idle)[0]


LOG_LIMIT = 200_000  # bytes; past it the log starts again, the old one kept as hook.log.old


def log(env, text: str) -> None:
    try:
        directory = session.state_dir(env)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "hook.log"
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            path.replace(directory / "hook.log.old")
        with open(path, "a") as out:
            out.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def main(stdin=sys.stdin, stdout=sys.stdout, env=os.environ) -> int:
    try:
        answer, why = judge(json.load(stdin), env)
        log(env, why)
        if answer:
            stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
    except Exception:  # a hook that fails must not stop the tool call
        log(env, "through: the hook failed\n" + traceback.format_exc())
    return 0
