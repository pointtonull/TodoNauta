"""Close this Claude Code session once the turn that runs it has ended (the last
step of `/done`).

Run it from a Bash call inside the session. It checks that CLAUDE_PID and
CLAUDE_CODE_SESSION_ID name a live interactive CLI session, starts a detached
waiter and returns at once, so the reply that follows is still written and the
Stop hooks still run. The waiter watches ~/.claude/sessions/<pid>.json: when
`status` has been `idle` for --settle seconds in a row (a Stop hook can send the
session back to `busy` once, so one idle reading is not enough) it sends SIGTERM
to the claude process. Claude Code then ends the session and runs the SessionEnd
hooks, as when the terminal tab is closed.

The waiter does nothing, and says why in the log, when the session ends first,
is replaced by /clear or /resume (the session id changes), or has not gone idle
within --max-wait minutes (a permission prompt left open, say). It never sends
SIGKILL.

  tn close              arm the waiter
  tn close --dry-run    check the session and say what would happen

Log: $XDG_STATE_HOME/todonauta/close.log (~/.local/state/todonauta/close.log).
Exit: 0 armed, 2 not an interactive Claude session this can close.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SESSIONS_DIR = Path(os.environ.get("TN_CLOSE_SESSIONS_DIR") or Path.home() / ".claude" / "sessions")
LOG = Path(
    os.environ.get("TN_CLOSE_LOG")
    or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "todonauta" / "close.log"
)
SETTLE = 3.0
MAX_WAIT_MINUTES = 15.0
INTERVAL = 0.5
GRACE = 10.0


class NotClosable(Exception):
    """This process is not a session `tn close` may close."""


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def process_start(pid: int) -> str | None:
    """`ps` lstart of the pid in the C locale, as Claude Code writes procStart, or None when there is no such process."""
    out = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=False, env=os.environ | {"LC_ALL": "C"}
    )
    return " ".join(out.stdout.split()) or None


def read_record(pid: int) -> dict | None:
    try:
        return json.loads((SESSIONS_DIR / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def same_process(pid: int, record: dict) -> bool:
    """True when `pid` is still the process that wrote `record` (a recycled pid has another start time)."""
    started = process_start(pid)
    return bool(started) and started == " ".join(str(record.get("procStart", "")).split())


def own_session() -> tuple[int, str, str]:
    """(pid, session id, procStart) of the session this command runs in; NotClosable says why when there is none."""
    pid, sid = os.environ.get("CLAUDE_PID", ""), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not (pid.isdigit() and sid):
        raise NotClosable("not run from a Claude Code session (CLAUDE_PID or CLAUDE_CODE_SESSION_ID is not set)")
    record = read_record(int(pid))
    if record is None:
        raise NotClosable(f"no session file for pid {pid} in {SESSIONS_DIR}")
    if record.get("sessionId") != sid:
        raise NotClosable(f"pid {pid} runs session {record.get('sessionId')}, not {sid}")
    if record.get("kind") != "interactive" or record.get("entrypoint") != "cli":
        raise NotClosable(f"only an interactive CLI session is closed here (this one is {record.get('kind')}/{record.get('entrypoint')})")
    if not same_process(int(pid), record):
        raise NotClosable(f"pid {pid} is not the process that started session {sid}")
    return int(pid), sid, " ".join(str(record["procStart"]).split())


def watch(pid, sid, started, settle=SETTLE, max_wait=MAX_WAIT_MINUTES * 60, interval=INTERVAL, clock=time.monotonic, sleep=time.sleep):
    """Wait until the session has been `idle` for `settle` seconds, then return "idle"; else return why not.

    "ended": the process is gone. "replaced": the session id changed (/clear, /resume). "timeout": never settled
    within `max_wait` seconds. Nothing is signalled here."""
    deadline = clock() + max_wait
    idle_since = None
    while True:
        record = read_record(pid)
        if record is None or process_start(pid) != started:
            return "ended"
        if record.get("sessionId") != sid:
            return "replaced"
        now = clock()
        if record.get("status") == "idle":
            idle_since = now if idle_since is None else idle_since
            if now - idle_since >= settle:
                return "idle"
        else:
            idle_since = None
        if now >= deadline:
            return "timeout"
        sleep(interval)


def terminate(pid: int, started: str, grace: float = GRACE, sleep=time.sleep) -> bool:
    """SIGTERM `pid` if it is still the same process; True when it is gone within `grace` seconds."""
    if process_start(pid) != started:
        return True
    os.kill(pid, signal.SIGTERM)
    for _ in range(int(grace / 0.5)):
        sleep(0.5)
        if process_start(pid) != started:
            return True
    return False


def worker(pid: int, sid: str, started: str, settle: float, max_wait: float) -> int:
    log(f"waiting: session {sid} (pid {pid}) closes after {settle:g}s idle, gives up after {max_wait / 60:g} min")
    outcome = watch(pid, sid, started, settle, max_wait)
    if outcome != "idle":
        log(f"not closed: {outcome}")
        return 0
    gone = terminate(pid, started)
    log(f"SIGTERM sent to pid {pid}: " + ("session ended" if gone else f"still running after {GRACE:g}s (not killed harder)"))
    return 0


def worker_command(pid: int, sid: str, started: str, settle: float, max_wait: float) -> list[str]:
    """The detached waiter: this module again, by the same interpreter (-P: the session's folder cannot shadow it)."""
    return [sys.executable, "-P", "-m", "todonauta.close", "--settle", str(settle), "--max-wait", str(max_wait),
            "--worker", str(pid), sid, started]


def spawn(cmd: list[str]) -> None:
    """Start `cmd` in a session of its own, its output appended to the log, and return at once."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as out:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, close_fds=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tn close", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settle", type=float, default=SETTLE, help=f"seconds `idle` must hold before closing (default {SETTLE:g})")
    ap.add_argument("--max-wait", type=float, default=MAX_WAIT_MINUTES, help=f"minutes before the waiter gives up (default {MAX_WAIT_MINUTES:g})")
    ap.add_argument("--dry-run", action="store_true", help="check the session and say what would happen; start nothing")
    ap.add_argument("--worker", nargs=3, metavar=("PID", "SID", "PROCSTART"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.worker:
        pid, sid, started = args.worker
        return worker(int(pid), sid, started, args.settle, args.max_wait * 60)
    try:
        pid, sid, started = own_session()
    except NotClosable as exc:
        print(f"tn close: {exc}", file=sys.stderr)
        return 2
    plan = f"session {sid} (pid {pid}) closes {args.settle:g}s after this turn ends (gives up after {args.max_wait:g} min)"
    if args.dry_run:
        print(f"tn close: would arm: {plan}")
        return 0
    spawn(worker_command(pid, sid, started, args.settle, args.max_wait))
    print(f"tn close: armed: {plan}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
