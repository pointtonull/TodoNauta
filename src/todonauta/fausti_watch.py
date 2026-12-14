"""FaustiMode's watcher: it keeps the tabs of a flagged iTerm2 window in two blocks (ADR-036, ADR-046).

Once a second it reads Claude Code's session files, ties each live session to its pane by the pane's tty, and, in each
window whose `user.faustiMode` reads `manual` or `auto` (`tn fausti`), moves a tab whose block changed. The blocks: the
tabs that are not working on the left (the user's move: `waiting`, `idle`, `shell`, `finished`), the working ones
(`busy`) on the right. A session's queue, most urgent first, is `waiting` (blocked mid-turn), `idle` (a session whose
status is `shell`, idle with a command left running in the background, too), `busy` (thinking), `finished` (idle, and
every task its `s.todo` binding holds is closed in its list); only `busy` is working.

- The bar has three zones, left to right: not working, working, and the tabs with no session (a shell, nvim, a claude
  that ended: the shells). No shell stands left of a tab with a session, so the end of the bar is the shells' and a tab
  never goes past them.
- A tab that leaves working goes right before the leftmost working tab; with none, it stays where it is. A tab that
  leaves not-working goes right after the rightmost working tab; with none, right after the rightmost other tab with a
  session (the user's rule, phase 1, corrected the same day; staying put is the author's, and the end of the Claude tabs
  replaced the right end of the bar, ADR-046's three zones).
- A session counts only while its claude runs: `ps` lists its pid, not stopped (Ctrl+Z), started when its file says.
- A tab with no session is a shell once it has read none for `SHELL_GRACE_MS` (`no_session`), so a session file half
  written or a pane just opened is no session ending. Every pass moves the shells left of a tab with a session right
  after the rightmost one, in their order (`settle`), a tab dragged there by hand and a bar from before included; the
  focused shell waits for the focus to leave it.
- A tab whose session starts (a shell, or a tab opened a moment ago, which iTerm2 puts at the bar's end) goes into
  its block like one that crosses: idle right before the leftmost working tab (none working: right after the rightmost
  other tab with a session), busy right after the rightmost working tab. A tab seen for the first time (the watcher
  starting, a new tab, a window just flagged) is recorded where it is and not moved, a shell's repair aside.
- Only a tab that goes from one block to the other moves, so a tab dragged by hand among the Claude tabs stays where it
  was put (`auto` aside: the close target below goes first of the others).
- The focused tab (the window's selected one) that starts working (the user sent it a message) moves at once and
  stays selected. One that stops working does not move: its change is not recorded, so it moves on the first pass
  after the focus leaves it; a session that starts under the focus idle waits the same way.
- A tab with no session yet is never the anchor of a move.
- Several changes in one pass are applied oldest status first.
- `manual` and `auto` order the tabs the same; `manual` never moves the focus. In a window flagged `auto`, while its
  focused tab is `busy`, a tab that left working since the last pass into an empty not-working block (no other tab
  not working) is selected: the first board to wait for the user; so is a tab whose turn ended since the last pass
  (`busy` or `waiting` then, `idle` now, `shell` included). The oldest status first, one a pass. The same holds while
  the focused tab has no session (a shell, a program that is not Claude Code), only if no key or click came for
  `fausti.SHELL_PAUSE_SECONDS` when the pass sees the turn end (else that turn end takes no focus), and for no `finished`
  turn end. A user who is idle that long in a shell, one that has read no session for `SHELL_GRACE_MS`, is taken to
  the leftmost board waiting or idle (`resting`, never a `finished` one) whenever there is one: the turn-end rule's
  skip is no loss, and a board that was there before the user sat down is found. Not a turn end, so it is not
  looked for while the focused tab has a session; it reads the idle time only from the moment 30 s could have passed
  since the last reading (`rest_after`), not each pass. The window is
  brought to the front only as far as the scope (`tn fausti --scope`, read at each such jump) reaches: `window`, the
  default, never; `app` in front of iTerm2's other windows while iTerm2 is the active app; `desktop` iTerm2 too, in
  front of any app. Not at once: once no key or click came for `fausti.PAUSE_SECONDS`, and given up if the user
  moved first (another tab or window, another app, the tab working); the latest jump replaces one still waiting
  (`Raise`, `async_raise`). A play or a close below raises nothing: it happened in that window. A tab seen for the first
  time, one whose session just started, or one that went idle while it had the focus never takes it as a turn end (a
  user idle in a shell is taken to it all the same, above). A turn that ends
  `finished` takes it too, once it has stayed so for `FINISHED_GRACE_MS` with its claude running (`/done` closes its
  session within that time), and only while the focus stays on a `busy` tab all along; until then it is no board.
  In the pass where the focused tab starts working (the user played it), the leftmost board not working takes the
  focus instead, the one that has waited longest (`head`; a tab with no session and a `finished` board in its grace
  are skipped, and with none left the focus stays). So does it in the pass after the focused tab closed (the user
  closed it, or its session did, and iTerm2 selected a neighbour: `closed_focus`), and with no board left the first
  tab takes it (`close_target`), as iTerm2's own late pick does when it comes; a tab that closes behind the focus
  moves nothing. iTerm2 often selects the first tab of the bar 0.1 to 1.7 s after a close, over a select made in
  between, so the passes in the next `RECHECK_MS` look again (`closed_again`): the first selects that tab again if the
  focus left it, the later ones only when the focus is on the bar's first tab, iTerm2's late pick, so a hand pick
  elsewhere is left alone. Better that the late pick need no second look: in `auto`, every pass keeps the close target
  of the tabs other than the focused one first in the bar, right after the focused tab when that is the first
  (`close_first`; a bar ordered as above has it there already, a busy first tab or a tab dragged left of the board is
  moved past, the one move of a tab that changed no block), so the tab iTerm2 picks last is the one the watcher selects.
- When the connection to iTerm2 closes, the watcher connects again to the same iTerm2 (the socket's peer pid) and
  goes on, its tabs seen anew; it stops when that iTerm2 quit or another answers (that one starts its own copy).
- On each connection it registers the FaustiMode status bar component (`todonauta.fausti_bar`), which shows a
  window's mode and cycles it on a click, and the load component (`todonauta.load_bar`), the Claude Code sessions
  working over those running. A registration that fails is logged and the tabs are ordered all the same.
- Each pass gives that component its window's mode's colour (`fausti_bar.Painter`): every pane of a flagged window
  gets its profile's status bar layout with the item yellow (manual) or green (auto), and a pane whose window went off
  gets the profile's layout back (dark red).

Stdlib only at import: the `iterm2` package (the `iterm2` extra) loads only when the watcher runs. Inside iTerm2, an
AutoLaunch script runs it on the script's own connection:

    import iterm2
    from todonauta import fausti_watch
    iterm2.run_forever(fausti_watch.async_watch)

From a shell, `python -m todonauta.fausti_watch` does the same (`--help`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
import traceback
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from todonauta import fausti, fausti_bar, todo

QUEUES = ("waiting", "idle", "busy", "finished")  # most urgent first; a rank is an index here
# The queue each status of a session file reads as. `shell` is an idle session that left a command running in the
# background (its turn ended with one): the user's move, like idle. `finished` is no status of a file: an idle session
# whose tasks are all closed is tagged so (`holds_only_closed`).
STATUS_QUEUE = {"waiting": "waiting", "idle": "idle", "shell": "idle", "busy": "busy"}
FINISHED = QUEUES.index("finished")
IDLE, BUSY = QUEUES.index("idle"), QUEUES.index("busy")
MID_TURN = (QUEUES.index("waiting"), BUSY)  # a board whose turn has not ended
WORKING, NOT_WORKING = "working", "not-working"  # the two blocks of a flagged window: not-working left, working right
SHELL = "no-session"  # the third zone, right of both blocks: the tabs with no claude (a shell, nvim, a claude that ended)
CLAUDE = (WORKING, NOT_WORKING)  # the blocks of a tab with a session
# How long a tab reads no session before it is a shell (`no_session`): a session file half written, a pane opened a
# moment ago, a claude stopped with Ctrl+Z and a status without a queue read as no session for a pass or two.
SHELL_GRACE_MS = 5000
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
POLL_SECONDS = 1.0
# How long a turn that ended `finished` waits before it takes `auto`'s focus: `/done` ends its turn `finished` and
# its claude is gone 4 to 5.5 s later (ADR-047's close, four of them measured), so a tab closing itself is not selected.
FINISHED_GRACE_MS = 8000
# How long after the pass that saw a close the passes look again (`closed_again`): iTerm2's late pick came up to 1.66 s
# after a close (44 closes, ADR-046), and the pass that saw the close may come right after the close, so one look a
# pass later is not enough. Passes come 1.3 s apart or so (measured), so two looks fit in the window after the first
# pass and a pick up to about 2.7 s after the close is always looked at.
RECHECK_MS = 3500


@dataclass(frozen=True)
class Board:
    """A tab's place in the queues: the queue's rank and since when, in ms (the session file's `statusUpdatedAt`)."""

    rank: int
    since: int


@dataclass(frozen=True)
class Session:
    """What a session file says: its board, its status as written (`shell` has idle's board), when its claude started
    (`procStart`; None in a file without it) and what ties it to its tasks (`sessionId`, `cwd`)."""

    board: Board
    status: str
    session_id: str | None = None
    cwd: str | None = None
    started: str | None = None


class Process(NamedTuple):
    """A row of `ps`: the process's tty (`??` for none), its state (`T` first when stopped) and its start (`lstart`)."""

    tty: str
    stat: str = ""
    started: str = ""


def read_sessions(directory: Path) -> dict[int, Session]:
    """{pid: Session} of the interactive sessions whose status reads as a queue; a file half-written, foreign or
    unreadable is skipped (the next pass reads it again)."""
    sessions = {}
    for path in Path(directory).glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("kind") != "interactive":
            continue
        status, pid, since = data.get("status"), data.get("pid"), data.get("statusUpdatedAt")
        if not isinstance(status, str) or not (queue := STATUS_QUEUE.get(status)):
            continue
        if isinstance(pid, int) and isinstance(since, (int, float)):
            text = {key: value if isinstance(value := data.get(key), str) and value else None
                    for key in ("sessionId", "cwd", "procStart")}
            sessions[pid] = Session(Board(QUEUES.index(queue), int(since)), status, text["sessionId"], text["cwd"],
                                    text["procStart"])
    return sessions


def running(sessions: Mapping[int, Session], procs: Mapping[int, Process]) -> dict[int, Session]:
    """The sessions whose claude runs (ADR-049): `ps` lists its pid, it is not stopped (Ctrl+Z: stat `T`), and it
    started when its file says (`procStart`, so a dead claude's pid taken by a later process is not it). A file with no
    `procStart` is taken on its pid alone."""
    kept = {}
    for pid, session in sessions.items():
        proc = procs.get(pid)
        if proc is None or proc.stat.startswith("T"):
            continue
        if session.started and session.started.split() != proc.started.split():
            continue
        kept[pid] = session
    return kept


def holds_only_closed(texts: list[str], tasks) -> bool:
    """Whether every task a session holds (`texts`, its `s.todo` binding) is closed in `tasks` (its list, dated
    sections included): `[x]`, `[f]`, `[m]` or `[w]`, with no open copy of the same text.

    Not when it holds no task (an idle board with none on record is the user's move) or when one of them is missing
    from the list (reworded, pruned): a board tagged finished by mistake takes the focus only after the grace, while
    one kept idle by mistake costs nothing (both sit in the not-working block)."""
    still_open = {task.text for task in tasks if task.status not in todo.FINISHED}
    closed = {task.text for task in tasks if task.status in todo.FINISHED}
    return bool(texts) and all(text in closed and text not in still_open for text in texts)


def mtime(path: Path | None) -> int | None:
    try:
        return path.stat().st_mtime_ns if path is not None else None
    except OSError:
        return None


def boards_by_tty(boards: Mapping[int, Board], procs: Mapping[int, Process]) -> dict[str, Board]:
    """{/dev/tty: Board}: a pid `ps` does not list, or with no terminal, is dropped; two sessions on one tty, the newest
    status wins."""
    by_tty: dict[str, Board] = {}
    for pid, board in boards.items():
        tty = procs[pid].tty if pid in procs else ""
        if tty in ("??", "-", ""):
            continue
        key = f"/dev/{tty}"
        if key not in by_tty or board.since > by_tty[key].since:
            by_tty[key] = board
    return by_tty


def tab_board(ttys, boards: dict[str, Board]) -> Board | None:
    """The board of a tab from its panes' ttys: the most urgent queue, then the oldest; None when no pane has one."""
    found = [boards[tty] for tty in ttys if tty in boards]
    return min(found, key=lambda board: (board.rank, board.since)) if found else None


def block(board: Board | None) -> str | None:
    """A board's block: `busy` is working, every other queue not-working; no board, no block."""
    return None if board is None else WORKING if board.rank == BUSY else NOT_WORKING


def place(order: list[str], blocks: Mapping[str, str | None], tab: str, to: str, entering: bool = False) -> list[str]:
    """`order` with `tab` moved to the edge of the working block: into not-working, right before the leftmost other
    working tab (with none, it stays where it is: no tab works any more, or, `entering` (its session starts), right
    after the rightmost other tab with a session); into working, right after the rightmost other working tab (with
    none, right after the rightmost other tab with a session). Where no other tab has a session it stays where it is.
    The end of the bar is no end: the tabs with no session are the third zone there (`settle`), so a tab never goes
    past them. Only working tabs are anchors, so a not-working tab stranded right of the working ones, or a tab with no
    block, keeps its place."""
    rest = [t for t in order if t != tab]
    working = [i for i, t in enumerate(rest) if blocks.get(t) == WORKING]
    claude = [i for i, t in enumerate(rest) if blocks.get(t) in CLAUDE]
    after = claude[-1] + 1 if claude else order.index(tab)
    if to == NOT_WORKING:
        at = working[0] if working else after if entering else order.index(tab)
    else:
        at = working[-1] + 1 if working else after
    return rest[:at] + [tab] + rest[at:]


def settle(order: list[str], blocks: Mapping[str, str | None], focused: str | None = None) -> tuple[list[str], list[str]]:
    """(new order, the tabs moved): the shells left of a tab with a session go right after the rightmost one, in
    their order, so none stands left of a Claude tab. A shell right of every Claude tab stays, and the focused one
    waits for the focus to leave, as a tab that stops working does."""
    claude = [i for i, t in enumerate(order) if blocks.get(t) in CLAUDE]
    stray = [t for t in order[:claude[-1]] if blocks.get(t) == SHELL and t != focused] if claude else []
    if not stray:
        return order, []
    rest = [t for t in order if t not in stray]
    at = rest.index(order[claude[-1]]) + 1
    return rest[:at] + stray + rest[at:], stray


def no_session(lost: Mapping[str, float], boards: Mapping[str, Board | None], now_ms: float) -> tuple[dict[str, float], set[str]]:
    """(new `lost`, the shells): `lost` is when each tab began to read no session (ms), kept while it does; a tab is a
    shell once it has read none for `SHELL_GRACE_MS`, so a session file half written, a pane just opened or a status
    without a queue for a pass or two is no session ending."""
    kept = {tab: lost.get(tab, now_ms) for tab, board in boards.items() if board is None}
    return kept, {tab for tab, since in kept.items() if now_ms - since >= SHELL_GRACE_MS}


def plan(order: list[str], boards: Mapping[str, Board | None], placed: Mapping[str, str | None], focused: str | None,
         shells: Collection[str] = ()):
    """(new order, new record, moves) for one window.

    `boards` is each tab's board now, `placed` the block each tab had where the last pass left it (None: no session
    yet, not a shell), `shells` the tabs that have had no session for a while (`no_session`), and the result's record
    is the same for the next pass: a block, `SHELL` for a shell, None for a tab with no session that is not one yet.

    A tab missing from `placed` (seen first: the watcher starting, a new tab, a window just flagged) is recorded where
    it stands and not moved. A tab that had no session and has one (a shell, or a tab opened a moment ago, its claude
    started) goes into its block. One whose session ended is a shell once `shells` says so, and every shell left of a
    tab with a session goes right after the rightmost one (`settle`), the first pass that sees it. The focused tab that
    stops working or is a stray shell keeps its place, so it moves once the focus leaves, while one that starts working
    (the user sent it a message) moves at once; the others whose block changed move, oldest status first. `moves` is
    [(tab, block)] in the order they were applied, the shells last.
    """
    record: dict[str, str | None] = {}
    changed: list[tuple[int, str, str, bool]] = []  # (since, tab, block now, its session starts)
    for tab in order:
        board = boards.get(tab)
        now = block(board)
        if board is None or now is None:  # no session (`now is None` for the type checker): the old block stands
            # until `shells` says it has been so for a while
            record[tab] = SHELL if tab in shells else placed.get(tab)
        elif tab not in placed:
            record[tab] = now
        else:
            before = record[tab] = placed[tab]  # where it stands until it moves: the anchors read this
            if now != before and (tab != focused or now == WORKING):
                changed.append((board.since, tab, now, before not in CLAUDE))
    new_order = list(order)
    moves = []
    for _, tab, now, entering in sorted(changed, key=lambda item: item[0]):
        new_order = place(new_order, record, tab, now, entering)
        record[tab] = now
        moves.append((tab, now))
    new_order, strays = settle(new_order, record, focused)
    moves.extend((tab, SHELL) for tab in strays)
    return new_order, record, moves


def focused_busy(boards: Mapping[str, Board | None], focused: str | None) -> bool:
    current = boards.get(focused) if focused is not None else None
    return current is not None and current.rank == BUSY


def pending_finished(seen: Mapping[str, int | None], boards: Mapping[str, Board | None], focused: str | None,
                     pending: Collection[str]) -> set[str]:
    """The tabs whose turn ended `finished` and that may still take the focus once the grace is over: a tab whose
    board is `finished` now and that was mid-turn at the last pass (`seen`) or was pending already.

    None while the focused tab is not `busy`: the user left the busy tab, so a finished board they did not play then
    must not call them back the next time they sit on a busy one."""
    if not focused_busy(boards, focused):
        return set()
    return {tab for tab, board in boards.items()
            if tab != focused and board is not None and board.rank == FINISHED
            and (seen.get(tab) in MID_TURN or tab in pending)}


def ripe(pending: Collection[str], boards: Mapping[str, Board | None], now_ms: float) -> set[str]:
    """The pending tabs whose `finished` board is `FINISHED_GRACE_MS` old at `now_ms`: their one chance at the focus."""
    return {tab for tab in pending if (board := boards.get(tab)) is not None and board.rank == FINISHED
            and now_ms - board.since >= FINISHED_GRACE_MS}


def focused_shell(boards: Mapping[str, Board | None], focused: str | None) -> bool:
    """Whether the focused tab has no session: a shell, a program that is not Claude Code, a claude stopped."""
    return focused is not None and focused in boards and boards[focused] is None


def jump(seen: Mapping[str, int | None], boards: Mapping[str, Board | None], focused: str | None,
         pending: Collection[str] = (), now_ms: float = 0, shell: bool = False) -> str | None:
    """`auto`'s focus: the tab to select this pass, or None (`manual` never calls it).

    Only while the focused tab is `busy`, or, with `shell`, has no session (`focused_shell`; the caller selects the tab
    only once the user is not active). The first board: a tab that left working since the last pass (`busy` in
    `seen`, `waiting` or `idle` now) while no other tab is not working. A `finished` turn end in `pending`
    (`pending_finished`) is no board until it is `ripe` at `now_ms`, then counts as one that just left. Also any tab
    whose turn ended since the last pass: mid-turn in `seen` and `idle` now, or ripe. With several, the oldest status
    first. `seen` (the last pass's rank of every tab, the focused one's included) is not `plan`'s record, which keeps
    the focused tab's old block: a tab that went idle while the user looked at it would read as a turn just ended once
    they left it for a busy one, and the focused tab would read as not working."""
    if not (focused_busy(boards, focused) or (shell and focused_shell(boards, focused))):
        return None
    done = ripe(pending, boards, now_ms)
    left = {tab for tab, board in boards.items()
            if tab != focused and board is not None and board.rank not in (BUSY, FINISHED) and seen.get(tab) == BUSY}
    left |= done
    others = any(board is not None and board.rank != BUSY and tab not in left and tab not in pending
                 for tab, board in boards.items())
    targets = (set() if others else left) | done | {
        tab for tab, board in boards.items()
        if tab != focused and board is not None and board.rank == IDLE and seen.get(tab) in MID_TURN}
    ended = [(board.since, tab) for tab, board in boards.items() if tab in targets and board is not None]
    return min(ended)[1] if ended else None


def resting(order: list[str], boards: Mapping[str, Board | None]) -> str | None:
    """The tab `auto` takes a user who is idle in a shell to: the leftmost board waiting or idle in `order` (the bar
    after this pass's moves), the one that has waited longest. Not a `finished` board (a session with nothing left to
    do), nor a working tab nor one with no session; None when no such tab is left."""
    return next((tab for tab in order
                 if (board := boards.get(tab)) is not None and board.rank not in (BUSY, FINISHED)), None)


def in_grace(board: Board | None, now_ms: float) -> bool:
    """Whether `board` is `finished` and younger than `FINISHED_GRACE_MS`: a `/done` session that may be closing."""
    return board is not None and board.rank == FINISHED and now_ms - board.since < FINISHED_GRACE_MS


def leftmost(order: list[str], boards: Mapping[str, Board | None], now_ms: float = 0) -> str | None:
    """The leftmost board not working in `order` (the bar after this pass's moves): a tab that stops working joins its
    block at the right end, so the leftmost has waited longest. Not a tab with no board (a shell), nor a `finished`
    board in its grace (`in_grace`); None when no tab is left."""
    for tab in order:
        board = boards.get(tab)
        if board is None or board.rank == BUSY or in_grace(board, now_ms):
            continue
        return tab
    return None


def close_target(order: list[str], boards: Mapping[str, Board | None], now_ms: float = 0) -> str | None:
    """Where a close of the focused tab sends `auto`'s focus: the `leftmost` board, or, with no board left, the first
    tab of the bar (busy or a shell), the one iTerm2's own late pick selects when it comes; a `finished` board in its
    grace is skipped there too. None only when no tab is left."""
    target = leftmost(order, boards, now_ms)
    if target is not None:
        return target
    return next((tab for tab in order if not in_grace(boards.get(tab), now_ms)), None)


def close_first(order: list[str], boards: Mapping[str, Board | None], focused: str | None,
                now_ms: float = 0) -> tuple[list[str], str | None]:
    """(new order, the tab moved): `order` with the `close_target` of the tabs other than `focused` in the bar's first
    place, or right after `focused` when that is the first tab, so it is the first tab once `focused` closes.

    iTerm2 selects twice when the focused tab closes, and the second pick, 0.07 to 1.7 s later, is always the first tab of
    the bar then (24 of 24 closes, ADR-046), a select made in between is lost, and iTerm2 keeps no selection memory the
    API can set. With the close target first, that pick lands where `closed_focus` selects and nothing jumps twice. It
    moves a tab that changed no block, a tab dragged by hand included; a bar `plan` ordered already has its leftmost
    board first (a board, or with none the first tab), so it moves nothing there. None when the tab is in place or no
    tab is left, and when the tab in that place is a `finished` board in its grace (`in_grace`): a `/done` session that
    is closing, which `plan` has just put there, is not moved past."""
    want = close_target([tab for tab in order if tab != focused], boards, now_ms)
    first = 1 if order[:1] == [focused] else 0
    if want is None or order[first:first + 1] == [want] or in_grace(boards.get(order[first]), now_ms):
        return order, None
    rest = [tab for tab in order if tab != want]
    return rest[:first] + [want] + rest[first:], want


def head(order: list[str], seen: Mapping[str, int | None], boards: Mapping[str, Board | None], focused: str | None,
         now_ms: float = 0) -> str | None:
    """`auto`'s focus once the user plays: the `leftmost` board, when the focused tab started working since the last
    pass (not working in `seen`, `busy` now: the user sent a message or answered a prompt); None when no board is
    left, or when the focused tab was seen first or just started.

    `seen`, not `plan`'s record: a tab whose turn ended under the focus keeps its old block there, so the user's
    reply to it moves nothing and would read as no change."""
    before = seen.get(focused) if focused is not None else None
    if before is None or before == BUSY or not focused_busy(boards, focused):
        return None
    return leftmost(order, boards, now_ms)


def focus_closed(order: list[str], last: str | None) -> bool:
    """Whether `last`, the tab that had the focus at the last pass, is gone from `order`: the user closed it, or its
    session did. Not when `last` is unknown (a first pass) or still open (a tab closed behind the focus)."""
    return last is not None and last not in order


def closed_focus(order: list[str], boards: Mapping[str, Board | None], last: str | None, focused: str | None,
                 now_ms: float = 0) -> str | None:
    """`auto`'s focus once the focused tab closed (`focus_closed`; iTerm2 selected another): the `close_target`, the
    `leftmost` board or, with none left, the first tab. None when the tab closed behind the focus, so it moves nothing;
    None too when iTerm2's pick, `focused`, already is that tab. `focused` may be None: iTerm2 can name the closed tab
    selected until its focus notification arrives."""
    if not focus_closed(order, last):
        return None
    target = close_target(order, boards, now_ms)
    return None if target == focused else target


def closed_again(order: list[str], boards: Mapping[str, Board | None], target: str | None, focused: str | None,
                 now_ms: float = 0, only_from: str | None = None) -> str | None:
    """`auto`'s look in a pass after a close: `target` again, when it still is the `close_target` and the focus is on
    another tab (or none). `target` is the close target the close left, whether that pass selected it or iTerm2 had
    already picked it.

    iTerm2 selects twice when the focused tab closes: a neighbour at once, then often the first tab of the bar 0.1 to
    1.7 s later, and a select made in between is lost; the late pick does not always come. None when `target` is None,
    holds the focus, or is no longer the close target (it closed, a board went left of it, or it works while a board
    is left).

    `only_from`, given for the looks after the first, is the tab the late pick selects (the bar's first tab as the pass
    read it, before its moves): the focus on any other tab is the user's and is left alone."""
    if target is None or target == focused or (only_from is not None and focused != only_from):
        return None
    return target if close_target(order, boards, now_ms) == target else None


class Recheck(NamedTuple):
    """What a close leaves for the looks of `closed_again`: the close target, when the looks end (ms) and whether a
    look has been made (the later ones act only on the late pick's signature)."""
    target: str
    until_ms: float
    looked: bool = False


@dataclass(frozen=True)
class Raise:
    """A window `auto` picked a tab in for a turn that ended, to bring to the front once the user pauses. `front` is
    (iTerm2 is the active app, its key window) when it was armed: any change means the user moved, and it is dropped."""
    window_id: str
    tab_id: str
    scope: str
    front: tuple


def reach(scope: str, active, key: str | None, window_id: str) -> bool:
    """Whether `scope` raises `window_id` now that iTerm2's active state is `active` and its key window `key`: never
    for `window`, nor for a window already key in an active iTerm2; `app` only while iTerm2 is active (None, unknown,
    is not); `desktop` over any app."""
    if active and key == window_id:
        return False
    return bool(active) if scope == "app" else scope == "desktop"


def idle_seconds() -> float | None:
    """Seconds since the last key or click, the clock `tn ask`'s away check reads; None when the system cannot tell."""
    from todonauta.ask.hook import idle_seconds as read

    return read()


def parse_procs(text: str) -> dict[int, Process]:
    """`ps -ax -o pid=,stat=,tty=,lstart=` as {pid: Process}: the start is the rest of the line (five words)."""
    table = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].isdigit():
            table[int(parts[0])] = Process(parts[2], parts[1], " ".join(parts[3:]))
    return table


async def async_read_ps() -> dict[int, Process]:
    """`ps`'s process table, without blocking the event loop the iTerm2 connection runs on. In the C locale, as Claude
    Code writes `procStart` (`ps` prints the start in the user's: "Mon  7 Dec" against "Mon Dec  7")."""
    process = await asyncio.create_subprocess_exec(
        "ps", "-ax", "-o", "pid=,stat=,tty=,lstart=", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
    out, _ = await process.communicate()
    return parse_procs(out.decode(errors="replace"))


class Watcher:
    """One pass over the flagged windows (`async_pass`), with what it keeps between passes: the record of each
    window (`placed`, each tab's block), each tab's rank at the last pass (`seen`, for `jump`), the finished turns waiting out their
    grace (`pending`, for `jump`), the tab that had the focus (`focus`, for `closed_focus`), the close target a close
    left and until when to look at it (`recheck`, for `closed_again`), each pane's tty (a pane's
    tty does not change), each idle session's finished tag (`finished`) and the raise waiting for a pause (`raising`).

    A pass fetches no layout: the library's `App` keeps its windows, tabs and selected tab current through the
    notifications `async_get_app` subscribes to (a session opened or closed, the layout, the focus)."""

    def __init__(self, app, sessions_dir: Path = SESSIONS_DIR, only_window: str | None = None, log=print, read_ps=None,
                 painter=None, clock=time.time, config: Path | None = None, idle=idle_seconds):
        self.app = app
        self.painter = painter  # a fausti_bar.Painter, run each pass on every window's mode; None paints nothing
        self.sessions_dir = Path(sessions_dir)
        self.only_window = only_window
        self.log = log
        self.read_ps = read_ps or async_read_ps
        self.clock = clock  # seconds since the epoch, as the session files' `statusUpdatedAt` counts (in ms)
        self.config = config  # the settings file the scope is read from, at each turn-end jump; None: fausti's own
        # seconds since the last key or click, run in a thread only while a raise waits or a turn ends under a shell
        self.idle = idle
        self.placed: dict[str, dict[str, str | None]] = {}
        self.lost: dict[str, dict[str, float]] = {}  # per window, when each tab began to read no session (ms)
        self.seen: dict[str, dict[str, int | None]] = {}
        self.pending: dict[str, set[str]] = {}
        self.focus: dict[str, str | None] = {}
        self.departed: dict[str, str] = {}  # the tab the focus left at the last pass, still open then (`async_order`)
        self.recheck: dict[str, Recheck] = {}  # the close target a close left, for the looks of `closed_again`
        self.ttys: dict[str, str] = {}
        self.finished: dict[str, tuple[tuple, bool]] = {}
        self.raising: Raise | None = None  # one for every window: the latest turn-end jump wins
        # per window, the time (ms) before which a user idle in a shell is not looked at again: the idle time only
        # grows (a key or click resets it), so it cannot reach `SHELL_PAUSE_SECONDS` sooner than that
        self.rest_after: dict[str, float] = {}

    def is_finished(self, session: Session) -> bool:
        """Whether the session is idle and every task it holds is closed (`holds_only_closed`). Its binding and its
        list are read again only when one of them, or the session's status, changed since the last pass; a list that
        cannot be read now is not finished, and is read again on the next pass. A `shell` session is never finished:
        the command it left running may still be its work."""
        if session.status != "idle" or not session.session_id or not session.cwd:
            return False
        path = todo.find_todo(session.cwd)
        key = (session.board.since, mtime(todo.task_file(session.session_id)), path, mtime(path))
        cached = self.finished.get(session.session_id)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            texts = todo.read_bindings(session.session_id)[0]
            tasks = todo.parse(todo.read_lines(path), live=False) if texts and path is not None else []
        except (OSError, ValueError, todo.TodoError):
            return False
        result = holds_only_closed(texts, tasks)
        self.finished[session.session_id] = (key, result)
        return result

    def board_of(self, session: Session) -> Board:
        return Board(FINISHED, session.board.since) if self.is_finished(session) else session.board

    async def async_flagged(self):
        """[(window, mode)] for each window flagged `manual` or `auto`."""
        return [(window, mode) for window, mode in await self.async_modes() if mode != fausti.DEFAULT]

    async def async_modes(self):
        """[(window, mode)] for each window looked at (every one, or `only_window`), off ones included."""
        windows = []
        open_ids = {window.window_id for window in self.app.terminal_windows}
        self.placed = {window_id: record for window_id, record in self.placed.items() if window_id in open_ids}
        self.lost = {window_id: tabs for window_id, tabs in self.lost.items() if window_id in open_ids}
        self.seen = {window_id: ranks for window_id, ranks in self.seen.items() if window_id in open_ids}
        self.pending = {window_id: tabs for window_id, tabs in self.pending.items() if window_id in open_ids}
        self.focus = {window_id: tab for window_id, tab in self.focus.items() if window_id in open_ids}
        self.departed = {window_id: tab for window_id, tab in self.departed.items() if window_id in open_ids}
        self.recheck = {window_id: look for window_id, look in self.recheck.items() if window_id in open_ids}
        self.rest_after = {window_id: at for window_id, at in self.rest_after.items() if window_id in open_ids}
        for window in self.app.terminal_windows:
            if self.only_window is not None and window.window_id != self.only_window:
                continue
            mode = fausti.mode_of(await window.async_get_variable(fausti.VARIABLE))
            if mode == fausti.DEFAULT:
                self.placed.pop(window.window_id, None)  # flagged again later, its tabs are seen anew
                self.lost.pop(window.window_id, None)
                self.seen.pop(window.window_id, None)
                self.pending.pop(window.window_id, None)
                self.focus.pop(window.window_id, None)
                self.departed.pop(window.window_id, None)
                self.recheck.pop(window.window_id, None)
            windows.append((window, mode))
        return windows

    async def async_tty(self, session) -> str | None:
        """The pane's tty, kept once read: a pane opened a moment ago may not have one yet, so it is asked again."""
        if session.session_id not in self.ttys:
            tty = await session.async_get_variable("tty")
            if not tty:
                return None
            self.ttys[session.session_id] = tty
        return self.ttys[session.session_id]

    async def async_pass(self) -> None:
        modes = await self.async_modes()
        if self.painter is not None:
            try:
                await self.painter.async_paint(modes)
            except Exception:  # the colour is not the order: the tabs are ordered all the same
                self.log(f"status bar colour failed:\n{traceback.format_exc()}")
        windows = [(window, mode) for window, mode in modes if mode != fausti.DEFAULT]
        armed = self.raising
        if windows:
            procs = await self.read_ps()
            sessions = running(read_sessions(self.sessions_dir), procs)
            boards = boards_by_tty({pid: self.board_of(session) for pid, session in sessions.items()}, procs)
            seen = {session.session_id for session in sessions.values()}
            self.finished = {sid: tag for sid, tag in self.finished.items() if sid in seen}
            live = set()
            for window, mode in windows:
                try:
                    await self.async_order(window, boards, live, mode)
                except Exception:  # a tab closed between the look and the move: the next pass tries again
                    self.log(f"{window.window_id}: no move this pass:\n{traceback.format_exc()}")
            self.ttys = {sid: tty for sid, tty in self.ttys.items() if sid in live}
        if self.raising is not None and self.raising is armed:  # one armed this pass waits for iTerm2 to show its select
            await self.async_raise(self.raising, windows)

    def arm(self, window, tab_id: str) -> None:
        """After a turn-end jump selected `tab_id` in `window`: drop any raise still waiting (the latest jump wins), then
        keep one when the scope reaches past the window and the window is not in front already."""
        self.raising = None
        scope, problem = fausti.read_scope(self.config or fausti.config_path())
        if problem:
            self.log(f"FaustiMode: {problem}")
        front = (getattr(self.app, "app_active", None), getattr(self.app, "current_terminal_window_id", None))
        if reach(scope, *front, window.window_id):
            self.raising = Raise(window.window_id, tab_id, scope, front)
            self.log(f"{window.window_id}: {scope}: raise for {tab_id} once no key or click came for "
                     f"{fausti.PAUSE_SECONDS:g} s")

    async def async_raise(self, waiting: Raise, windows) -> None:
        """Bring the waiting raise's window to the front (and iTerm2, for `desktop`) once the user has paused; drop it
        when the user moved first: another tab picked or the tab closed, the tab working or with no session, the window
        no longer `auto`, or iTerm2's active state or key window changed since it was armed."""
        window = next((w for w, mode in windows if w.window_id == waiting.window_id and mode == "auto"), None)
        current = window.current_tab if window is not None else None
        rank = self.seen.get(waiting.window_id, {}).get(waiting.tab_id)
        front = (getattr(self.app, "app_active", None), getattr(self.app, "current_terminal_window_id", None))
        why = ("the window is no longer auto" if window is None else
               "another tab was picked" if current is None or current.tab_id != waiting.tab_id else
               "the tab is working or has no session" if rank is None or rank == BUSY else
               "the user moved to another window or app" if front != waiting.front else None)
        seconds = None
        if why is None:
            seconds = await asyncio.to_thread(self.idle)
            if seconds is None:
                why = "the time since the last key or click is unknown"
            elif seconds < fausti.PAUSE_SECONDS:
                return
        self.raising = None
        if why is not None or window is None:
            self.log(f"{waiting.window_id}: {waiting.scope}: no raise for {waiting.tab_id}, {why}")
            return
        try:
            await window.async_activate()
            if waiting.scope == "desktop":
                await self.app.async_activate(raise_all_windows=False, ignoring_other_apps=True)
            self.log(f"{waiting.window_id}: {waiting.scope}: raised for {waiting.tab_id}, {seconds:.0f} s without input")
        except Exception:
            self.log(f"{waiting.window_id}: no raise for {waiting.tab_id}:\n{traceback.format_exc()}")

    async def async_order(self, window, boards: dict[str, Board], live: set, mode: str = "manual") -> None:
        """Order one window's tabs, then select the tab `jump` names. The records are kept before the select, so a
        failed move is tried again next pass, jump included, and a failed select is only logged."""
        tabs = {tab.tab_id: tab for tab in window.tabs}
        order = list(tabs)
        now = {}
        for tab_id, tab in tabs.items():
            ttys = []
            # all_sessions, not sessions: while a pane is maximized (a draft, a `tn ask` form) iTerm2 lists only that
            # one in `sessions`, so the Claude pane read as no session and the focus missed its jump (docs/fausti-tab-after-answer.md)
            for session in tab.all_sessions:
                live.add(session.session_id)
                ttys.append(await self.async_tty(session))
            now[tab_id] = tab_board(ttys, boards)
        current = window.current_tab
        focused = current.tab_id if current is not None else None
        now_ms = self.clock() * 1000
        self.lost[window.window_id], shells = no_session(self.lost.get(window.window_id, {}), now, now_ms)
        new_order, record, moves = plan(order, now, self.placed.get(window.window_id, {}), focused, shells)
        seen = self.seen.get(window.window_id, {})
        auto = mode == "auto"  # `manual` is ordered the same and never moves the focus
        pending = pending_finished(seen, now, focused, self.pending.get(window.window_id, set())) if auto else set()
        last = self.focus.get(window.window_id)
        gone = self.departed.pop(window.window_id, None)
        if last in new_order and gone is not None and gone not in new_order:
            last = gone  # iTerm2 sent the new selection before the layout that drops the closed tab: a pass between
        shut = auto and focus_closed(new_order, last)
        closed = closed_focus(new_order, now, last, focused, now_ms) if auto else None  # the user's act, as a play is
        played = head(new_order, seen, now, focused, now_ms) if auto else None
        look = self.recheck.get(window.window_id) if auto else None
        if look is not None and now_ms >= look.until_ms:
            look = None  # iTerm2's late pick has had its time
        # the late pick selects the bar's first tab as iTerm2 has it: `order`, this pass's moves not made yet
        again = (closed_again(new_order, now, look.target, focused, now_ms, order[0] if look.looked else None)
                 if look is not None and order else None)
        lead = closed or played or again  # it beats a turn end
        target = lead or (jump(seen, now, focused, pending, now_ms, shell=True) if auto else None)
        idle, skipped, rested = None, None, False  # the idle time is a subprocess: read for a shell only, never each pass
        if target is not None and not lead and focused_shell(now, focused):
            idle = await asyncio.to_thread(self.idle)
            if idle is None or idle < fausti.SHELL_PAUSE_SECONDS:
                why = "the time since the last key or click is unknown" if idle is None else \
                    f"a key or click came {idle:.0f} s before"
                skipped = (f"{window.window_id}: {mode}: no focus to {target}, its turn ended while {focused} had no "
                           f"session but {why}")
                target = None
        elif auto and target is None and focused in shells and (waits := resting(new_order, now)) is not None:
            # no turn ended, yet the user is in a shell and a board waits: go to it once they have been idle long
            # enough. The pass that read the idle time above is not read again, and a board that is not there reads none.
            if now_ms >= self.rest_after.get(window.window_id, 0):
                idle = await asyncio.to_thread(self.idle)
                wait = 0.0 if idle is None else max(fausti.SHELL_PAUSE_SECONDS - idle, 0.0)
                self.rest_after[window.window_id] = now_ms + wait * 1000
                if idle is not None and wait == 0:
                    target, rested = waits, True
        if auto:  # the tab the focus will be on is the one that may close: the close target goes first of the others
            new_order, front = close_first(new_order, now, target if target is not None else focused, now_ms)
            if front is not None:
                moves.append((front, "the front"))
        if new_order != order:
            await window.async_set_tabs([tabs[tab_id] for tab_id in new_order])
            self.log(f"{window.window_id}: {', '.join(f'{tab} to {to}' for tab, to in moves)}: "
                     f"{' '.join(new_order)}")
        if skipped:
            self.log(skipped)
        self.placed[window.window_id] = record
        self.seen[window.window_id] = {tab_id: board.rank if board else None for tab_id, board in now.items()}
        self.pending[window.window_id] = pending - ripe(pending, now, now_ms)  # a ripe tab has had its chance
        self.focus[window.window_id] = target if target is not None else focused
        # for the next pass only: the focus left a tab that is still open, and iTerm2's layout notification may be
        # about to say that tab closed (the user's own switch is not followed by a close a pass later)
        if auto and last is not None and last in new_order and focused not in (None, last):
            self.departed[window.window_id] = last
        # looked at in the passes of the next `RECHECK_MS` (`closed_again`): the close target a close left, selected
        # or already picked; a hold does not end the looks (the late pick may still come), a target that is no
        # longer the close target does, and so does a new close that has none
        target_now = close_target(new_order, now, now_ms) if auto else None
        if target_now is not None and focus_closed(new_order, last):
            self.recheck[window.window_id] = Recheck(target_now, now_ms + RECHECK_MS)
        elif look is not None and target_now == look.target:
            self.recheck[window.window_id] = look._replace(looked=True)
        else:
            self.recheck.pop(window.window_id, None)
        if shut and closed is None and focused is not None:  # a close seen, iTerm2's pick already is the close target
            what = "the leftmost board" if focused == leftmost(new_order, now, now_ms) else "the first tab, no board left"
            self.log(f"{window.window_id}: {mode}: {last} closed, the focus is on {focused}, {what}")
        if target is not None:
            try:
                await tabs[target].async_activate(order_window_front=False)
                what = "the leftmost board" if target == leftmost(new_order, now, now_ms) else "the first tab, no board left"
                why = (f"{what}, {last} closed" if closed else
                       f"the leftmost board, {focused} started working" if played else
                       f"{what} again, iTerm2 picked {focused} after a close" if again else
                       f"it waits, and {focused} had no session, {idle:.0f} s without input" if rested else
                       f"its turn ended while {focused} had no session, {idle:.0f} s without input"
                       if idle is not None else f"its turn ended while {focused} was busy")
                self.log(f"{window.window_id}: {mode}: focus to {target}, {why}")
            except Exception:
                self.log(f"{window.window_id}: no focus to {target}:\n{traceback.format_exc()}")
            else:
                if not lead:  # a play or a close happened in this window, so it is in front already
                    self.arm(window, target)


def connection_closed(connection) -> bool:
    """Whether the websocket to iTerm2 is closing or closed (websockets' legacy and new clients both keep `state`)."""
    state = getattr(getattr(connection, "websocket", None), "state", None)
    return getattr(state, "name", None) in ("CLOSING", "CLOSED")


SOL_LOCAL, LOCAL_PEERPID = 0, 2  # macOS <sys/un.h>: the pid at the other end of a unix socket
RECONNECT_DELAYS = (1, 2, 4, 8, 16, 30)  # seconds before each try: about a minute, then it gives up


def iterm_pid(connection) -> int | None:
    """The pid of the iTerm2 that serves `connection` (its unix socket's peer); None when that cannot be read."""
    try:
        return connection.websocket.transport.get_extra_info("socket").getsockopt(SOL_LOCAL, LOCAL_PEERPID) or None
    except (AttributeError, OSError, TypeError):
        return None


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def async_connect():
    """A new connection to iTerm2. The library's App is forgotten first, so `async_get_app` builds the next one on
    this connection: the library forgets it only when `run_until_complete` or `run_forever` return."""
    import iterm2
    from iterm2.app import invalidate_app

    invalidate_app()
    return await iterm2.Connection.async_create()


CLOSED = object()  # what async_until_closed returns when the connection closed first


async def async_until_closed(connection, coroutine):
    """The coroutine's result, or CLOSED when the connection closes before it ends (it is cancelled then, and an
    error it raised because the connection went counts as closed too)."""
    closed = asyncio.ensure_future(connection.websocket.wait_closed())
    work = asyncio.ensure_future(coroutine)
    try:
        await asyncio.wait({work, closed}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done() or (work.exception() is not None and connection_closed(connection)):
            return CLOSED
        return work.result()
    finally:
        for task in (work, closed):
            if not task.done():
                task.cancel()


async def async_passes(connection, watcher: Watcher, seconds: float, log) -> None:
    """Run a pass every `seconds` until the connection closes; a pass that fails is logged and the next one runs.

    Each pass and each wait race `wait_closed()`: the library never answers an RPC whose socket went, so a pass that
    was waiting on iTerm2 when the connection closed would wait forever. It is cancelled instead."""

    async def one_pass():
        try:
            await watcher.async_pass()
        except Exception:
            if not connection_closed(connection):
                log(f"pass failed:\n{traceback.format_exc()}")

    closed = asyncio.ensure_future(connection.websocket.wait_closed())
    running = None
    try:
        while not closed.done() and not connection_closed(connection):
            running = asyncio.ensure_future(one_pass())
            await asyncio.wait({running, closed}, return_when=asyncio.FIRST_COMPLETED)
            if closed.done() or connection_closed(connection):
                break
            await asyncio.wait({closed}, timeout=seconds)
    finally:
        for task in (running, closed):
            if task is not None and not task.done():
                task.cancel()


async def async_reconnect(pid: int | None, connect, read_pid, is_alive, delays, log):
    """A new connection to the iTerm2 whose pid is `pid`, or None when there is none to have.

    Only the same iTerm2: a new one starts its own AutoLaunch copy, and two copies would both move the same tab. So
    an unknown pid, an iTerm2 that quit and another iTerm2 answering end the watch; a refusal is tried again after
    each of `delays` (seconds) and then ends it too."""
    if pid is None:
        log("the connection to iTerm2 closed and which iTerm2 served it is unknown: no more passes")
        return None
    for delay in delays:
        await asyncio.sleep(delay)
        if not is_alive(pid):
            log(f"iTerm2 ({pid}) quit: no more passes")
            return None
        try:
            connection = await connect()
        except Exception as error:
            log(f"reconnecting to iTerm2 ({pid}) failed: {error!r}")
            continue
        other = read_pid(connection)
        if other == pid:
            log(f"reconnected to iTerm2 ({pid})")
            return connection
        with contextlib.suppress(Exception):
            await connection.websocket.close()
        log(f"iTerm2 ({pid}) went and {other or 'an unknown one'} answered: no more passes (it runs its own copy)")
        return None
    log(f"iTerm2 ({pid}) refused {len(delays)} reconnects: no more passes")
    return None


async def async_register_bar(connection, app, log, register) -> None:
    """Register the status bar component on this connection; a failure is logged and the passes go on without it."""
    try:
        if await async_until_closed(connection, register(connection, app, log)) is not CLOSED:
            log("FaustiMode's status bar component is registered")
    except Exception as error:
        log(f"the status bar component is not registered: {type(error).__name__}: {error}")


async def async_register_load(connection, log, register=None) -> None:
    """Register the load component (`load_bar.async_register` when `register` is None) on this connection; a failure
    is logged and the passes go on without it."""
    if register is None:
        from todonauta import load_bar  # imported here: it imports this module

        register = load_bar.async_register
    try:
        if await async_until_closed(connection, register(connection, log)) is not CLOSED:
            log("the load status bar component is registered")
    except Exception as error:
        log(f"the load status bar component is not registered: {type(error).__name__}: {error}")


async def async_watch(connection, sessions_dir: Path = SESSIONS_DIR, only_window: str | None = None,
                      seconds: float = POLL_SECONDS, log=print, connect=async_connect, read_pid=iterm_pid,
                      is_alive=alive, delays=RECONNECT_DELAYS, register_bar=fausti_bar.async_register,
                      painter=fausti_bar.rpc_painter, register_load=None, config: Path | None = None) -> None:
    """Register the status bar components (`fausti_bar`, then `load_bar`) and run a pass every `seconds`
    (`async_passes`). When the connection closes, connect again to the same iTerm2 (`async_reconnect`) and go on with a
    new watcher, which records the tabs anew, and new registrations (one ends with its connection); return when there
    is no iTerm2 to reconnect to. Each watcher paints with `painter(connection, log)`, whose panes are read anew too.
    `connect`, `read_pid`, `is_alive`, `delays`, `register_bar`, `painter` and `register_load` are there for the
    tests; `config` is the settings file the scope is read from (None: `tn fausti`'s own)."""
    import iterm2

    while True:
        pid = read_pid(connection)
        app = await async_until_closed(connection, iterm2.async_get_app(connection))
        if app is not CLOSED:
            await async_register_bar(connection, app, log, register_bar)
        if app is not CLOSED and not connection_closed(connection):
            await async_register_load(connection, log, register_load)
        if app is not CLOSED and not connection_closed(connection):
            watcher = Watcher(app, sessions_dir, only_window, log, painter=painter(connection, log), config=config)
            await async_passes(connection, watcher, seconds, log)
        log("the connection to iTerm2 closed")
        connection = await async_reconnect(pid, connect, read_pid, is_alive, delays, log)
        if connection is None:
            return


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m todonauta.fausti_watch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=f"""\
Keep the tabs of each window flagged by `tn fausti manual` (or auto) in
FaustiMode's two blocks: the tabs not working (waiting, idle, finished) on the
left, the busy ones on the right. The tabs with no Claude Code session (a shell,
nvim, a claude that ended) stay right of both, never left of a tab with one: a
tab that has read no session for {SHELL_GRACE_MS / 1000:g} s goes there, and a tab whose session
starts joins its block.

manual never moves the focus. In a window flagged auto, while the focused tab is
busy, the first tab to stop working takes the focus, and so does any tab whose
turn ends; while the focused tab runs no Claude Code session (a shell), they
do too, if no key or click came for {fausti.SHELL_PAUSE_SECONDS:g} s. A shell left alone that long
is taken to the leftmost tab waiting or idle, with no turn ending. In both, the
focused tab moves at once when it starts working; in auto, the leftmost tab not
working then takes the focus, as it does when the focused tab closes (with no
such tab left, the first tab). That tab is kept first in the bar, so the tab
iTerm2 picks last after a close is the same one. When a turn ends while you are
elsewhere, the scope set by `tn fausti --scope` may also bring the window to
the front.

While it runs, it offers two status bar components: the FaustiMode switch and
the load (the Claude Code sessions working over those running). It runs until
interrupted or until the iTerm2 it connected to quits; a dropped connection to
that iTerm2 is opened again. `tn fausti --help` says what it needs.""")
    parser.add_argument("--sessions", type=Path, default=SESSIONS_DIR, metavar="DIR",
                        help="Claude Code's session files (default: ~/.claude/sessions)")
    parser.add_argument("--window", metavar="ID", help="act on this window id only (the rest are left alone, flagged or not)")
    parser.add_argument("--seconds", type=float, default=POLL_SECONDS, metavar="S", help="seconds between passes (default: %(default)s)")
    parser.add_argument("--config", type=Path, metavar="FILE",
                        help="read the scope from this file (default: the one tn fausti --scope writes)")
    args = parser.parse_args(argv)
    try:
        import iterm2
    except ImportError:
        print(f"fausti_watch needs the iterm2 package: {fausti.INSTALL_HINT}", file=sys.stderr)
        return 1

    async def run(connection):
        await async_watch(connection, args.sessions, args.window, args.seconds, lambda line: print(line, flush=True),
                          config=args.config)

    asyncio.set_event_loop(asyncio.new_event_loop())  # iterm2 asks for the current loop, which 3.14 no longer makes
    try:
        iterm2.Connection().run_until_complete(run, False)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
