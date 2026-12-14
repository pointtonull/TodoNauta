"""FaustiMode's watcher (`todonauta.fausti_watch`, ADR-046): the order is pure functions, the passes run on fakes."""

import asyncio
import inspect
import json
import os
import subprocess
import sys

import pytest

from todonauta import fausti, fausti_watch, todo
from todonauta.fausti_watch import (FINISHED_GRACE_MS, NOT_WORKING, QUEUES, RECHECK_MS, SHELL, SHELL_GRACE_MS,
                                    WORKING, Board, Process,
                                    Recheck, Session, Watcher,
                                    block, boards_by_tty, close_target, closed_again, closed_focus, head,
                                    holds_only_closed, jump,
                                    leftmost, no_session,
                                    parse_procs, pending_finished, place, plan, reach, read_sessions, ripe, running,
                                    settle, tab_board)

STARTED = "Mon Dec  7 04:50:53 2026"  # `procStart` as Claude Code writes it, `ps -o lstart=` in the C locale


def board(status, since=0):
    return Board(QUEUES.index(status), since)


def rank(status):
    return QUEUES.index(status)


def write_session(directory, pid, status, since=0, kind="interactive", **more):
    (directory / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "kind": kind, "status": status, "statusUpdatedAt": since, **more}), encoding="utf-8")


def boards(sessions):
    return {pid: session.board for pid, session in sessions.items()}


# ---- reading the session files ----------------------------------------------------------------------------------


def test_an_interactive_session_in_a_queue_is_read_with_its_rank_and_time(tmp_path):
    write_session(tmp_path, 11, "waiting", 100)
    write_session(tmp_path, 12, "idle", 200)
    write_session(tmp_path, 13, "busy", 300)
    assert boards(read_sessions(tmp_path)) == {11: board("waiting", 100), 12: board("idle", 200),
                                               13: board("busy", 300)}


def test_a_session_is_read_with_what_ties_it_to_its_process_and_its_tasks(tmp_path):
    write_session(tmp_path, 11, "idle", 100, sessionId="abc", cwd="/p", procStart=STARTED)
    assert read_sessions(tmp_path) == {11: Session(board("idle", 100), "idle", "abc", "/p", STARTED)}


def test_a_key_that_is_not_text_reads_as_missing(tmp_path):
    write_session(tmp_path, 11, "idle", 100, sessionId=7, cwd="", procStart=None)
    assert read_sessions(tmp_path) == {11: Session(board("idle", 100), "idle")}


def test_shell_is_the_idle_queue_and_keeps_its_own_status(tmp_path):
    write_session(tmp_path, 11, "shell", 100)
    assert read_sessions(tmp_path) == {11: Session(board("idle", 100), "shell")}


@pytest.mark.parametrize("status", ["finished", "", None, "Busy", "Shell", 3])
def test_a_status_that_is_no_queue_is_skipped(tmp_path, status):
    write_session(tmp_path, 11, status)
    assert read_sessions(tmp_path) == {}


def test_a_session_that_is_not_interactive_is_skipped(tmp_path):
    write_session(tmp_path, 11, "busy", kind="sdk-cli")
    assert read_sessions(tmp_path) == {}


@pytest.mark.parametrize("text", ['{"pid": 11, "kind": "interac', "[]", '{"kind": "interactive", "status": "busy"}',
                                  '{"pid": "11", "kind": "interactive", "status": "busy", "statusUpdatedAt": 1}',
                                  '{"pid": 11, "kind": "interactive", "status": "busy"}'])
def test_a_half_written_or_foreign_file_is_skipped_and_the_rest_read(tmp_path, text):
    (tmp_path / "bad.json").write_text(text, encoding="utf-8")
    write_session(tmp_path, 12, "idle", 5)
    assert boards(read_sessions(tmp_path)) == {12: board("idle", 5)}


def test_a_missing_directory_reads_as_no_sessions(tmp_path):
    assert read_sessions(tmp_path / "none") == {}


# ---- whose claude runs (ADR-049) --------------------------------------------------------------------------------


def test_ps_rows_are_read_with_the_start_as_the_rest_of_the_line_one_space_apart():
    text = f"  4355 S+   ttys025  {STARTED}\n   97 Ss   ??       Mon Dec  7 01:02:03 2026\nPID junk\n"
    assert parse_procs(text) == {4355: Process("ttys025", "S+", "Mon Dec 7 04:50:53 2026"),
                                 97: Process("??", "Ss", "Mon Dec 7 01:02:03 2026")}


def session(status="idle", started: str | None = STARTED, since=0, session_id=None, cwd=None):
    return Session(board(fausti_watch.STATUS_QUEUE[status], since), status, session_id, cwd, started)


def test_a_session_whose_claude_runs_is_kept():
    assert running({11: session()}, {11: Process("ttys011", "S+", STARTED)}) == {11: session()}


def test_a_dead_pid_is_no_session():
    assert running({11: session()}, {}) == {}


@pytest.mark.parametrize("stat", ["T", "T+", "TN"])
def test_a_claude_stopped_with_ctrl_z_is_no_session(stat):
    assert running({11: session()}, {11: Process("ttys011", stat, STARTED)}) == {}


def test_a_pid_taken_by_a_later_process_is_no_session():
    later = "Mon Dec  7 09:00:00 2026"
    assert running({11: session()}, {11: Process("ttys011", "S", later)}) == {}


def test_the_start_is_compared_word_by_word():
    assert running({11: session(started="Mon Dec 7 04:50:53 2026")}, {11: Process("ttys011", "S", STARTED)})


def test_a_file_with_no_start_is_taken_on_its_pid():
    assert running({11: session(started=None)}, {11: Process("ttys011", "S", STARTED)}) == {11: session(started=None)}


def test_a_new_claude_on_the_tty_of_a_stopped_one_is_the_tabs_board():
    """Ctrl+Z, then a new claude in the same shell: the stopped one's newer status must not hide it."""
    sessions = {11: session("idle", since=100), 12: session("busy", since=300)}
    procs = {11: Process("ttys004", "S+", STARTED), 12: Process("ttys004", "T", STARTED)}
    assert boards_by_tty(boards(running(sessions, procs)), procs) == {"/dev/ttys004": board("idle", 100)}


# ---- from a pid to a pane ---------------------------------------------------------------------------------------


def test_a_live_pid_is_keyed_by_its_device_path():
    assert boards_by_tty({11: board("idle")}, {11: Process("ttys004")}) == {"/dev/ttys004": board("idle")}


def test_a_pid_ps_does_not_list_is_dead_and_dropped():
    assert boards_by_tty({11: board("idle")}, {}) == {}


@pytest.mark.parametrize("tty", ["??", "-", ""])
def test_a_process_with_no_terminal_is_dropped(tty):
    assert boards_by_tty({11: board("idle")}, {11: Process(tty)}) == {}


def test_two_sessions_on_one_tty_the_newest_status_wins():
    sessions = {11: board("busy", 100), 12: board("waiting", 300), 13: board("idle", 200)}
    ps = {11: Process("ttys004"), 12: Process("ttys004"), 13: Process("ttys004")}
    assert boards_by_tty(sessions, ps) == {"/dev/ttys004": board("waiting", 300)}


def test_a_tab_takes_its_most_urgent_pane_then_the_oldest():
    boards = {"/dev/a": board("busy", 1), "/dev/b": board("idle", 300), "/dev/c": board("idle", 200)}
    assert tab_board(["/dev/a", "/dev/b", "/dev/c"], boards) == board("idle", 200)


def test_a_tab_with_no_pane_in_a_queue_has_no_board():
    assert tab_board(["/dev/a", None], {"/dev/b": board("idle")}) is None


# ---- where a tab goes -------------------------------------------------------------------------------------------


NW, WK = NOT_WORKING, WORKING


@pytest.mark.parametrize("status, expected", [("waiting", NW), ("idle", NW), ("finished", NW), ("busy", WK)])
def test_only_busy_is_working(status, expected):
    assert block(board(status)) == expected


def test_no_board_is_no_block():
    assert block(None) is None


def test_a_tab_that_leaves_working_goes_right_before_the_leftmost_working_tab():
    blocks = {"A": NW, "B": NW, "C": WK, "D": WK, "X": WK}
    assert place(["A", "B", "C", "D", "X"], blocks, "X", NW) == ["A", "B", "X", "C", "D"]


def test_a_tab_that_leaves_not_working_goes_right_after_the_rightmost_working_tab():
    blocks = {"X": NW, "A": NW, "C": WK, "D": WK}
    assert place(["X", "A", "C", "D"], blocks, "X", WK) == ["A", "C", "D", "X"]


def test_with_no_tab_not_working_it_still_goes_right_before_the_leftmost_working_tab_after_a_shell():
    blocks = {"S": None, "C": WK, "D": WK, "X": WK}
    assert place(["S", "C", "D", "X"], blocks, "X", NW) == ["S", "X", "C", "D"]


def test_the_last_tab_to_stop_working_stays_where_it_is():
    """No other tab works: every tab is in the not-working block already, so X is not moved past a shell or a
    not-working tab, whichever side they are on."""
    assert place(["S", "X", "A"], {"S": None, "X": WK, "A": NW}, "X", NW) == ["S", "X", "A"]
    assert place(["A", "X", "S"], {"A": NW, "X": WK, "S": None}, "X", NW) == ["A", "X", "S"]
    assert place(["X", "A"], {"X": WK, "A": NW}, "X", NW) == ["X", "A"]


def test_with_no_tab_working_it_goes_right_after_the_last_tab_with_a_session_never_past_a_shell():
    """The bar's right end is the shells' (ADR-046's three zones): `X A S` gave `A S X`, a shell left of a Claude tab."""
    assert place(["X", "A", "S"], {"X": NW, "A": NW, "S": SHELL}, "X", WK) == ["A", "X", "S"]
    assert place(["S", "X", "A", "T"], {"S": SHELL, "X": NW, "A": NW, "T": SHELL}, "X", WK) == ["S", "A", "X", "T"]
    assert place(["X", "A", "U"], {"X": NW, "A": NW, "U": None}, "X", WK) == ["A", "X", "U"]


def test_a_tab_that_starts_working_with_no_other_session_stays_where_it_is():
    assert place(["S", "X", "T"], {"S": SHELL, "X": NW, "T": SHELL}, "X", WK) == ["S", "X", "T"]


def test_a_tab_whose_session_starts_idle_goes_right_before_the_leftmost_working_tab():
    blocks = {"A": NW, "C": WK, "D": WK, "S": SHELL, "X": SHELL}
    assert place(["A", "C", "D", "S", "X"], blocks, "X", NW, entering=True) == ["A", "X", "C", "D", "S"]


def test_a_tab_whose_session_starts_idle_with_no_tab_working_goes_after_the_last_tab_with_a_session():
    blocks = {"A": NW, "B": NW, "S": SHELL, "X": SHELL}
    assert place(["A", "B", "S", "X"], blocks, "X", NW, entering=True) == ["A", "B", "X", "S"]
    assert place(["S", "X"], {"S": SHELL, "X": SHELL}, "X", NW, entering=True) == ["S", "X"]


def test_a_tab_that_stops_working_with_no_tab_working_still_stays_when_it_is_not_entering():
    blocks = {"A": NW, "B": NW, "S": SHELL, "X": WK}
    assert place(["A", "B", "S", "X"], blocks, "X", NW) == ["A", "B", "S", "X"]


# ---- the shells' zone -------------------------------------------------------------------------------------------


def test_a_shell_left_of_a_tab_with_a_session_goes_right_after_the_last_one_in_its_order():
    blocks = {"S1": SHELL, "A": NW, "S2": SHELL, "B": WK, "S3": SHELL}
    assert settle(["S1", "A", "S2", "B", "S3"], blocks) == (["A", "B", "S1", "S2", "S3"], ["S1", "S2"])


def test_the_shells_right_of_every_tab_with_a_session_stay_and_so_does_a_bar_with_no_session_at_all():
    assert settle(["A", "B", "S1", "S2"], {"A": NW, "B": WK, "S1": SHELL, "S2": SHELL}) == (["A", "B", "S1", "S2"], [])
    order = ["S1", "S2"]
    assert settle(order, {"S1": SHELL, "S2": SHELL}) == (order, [])


def test_a_tab_with_no_session_yet_is_no_shell_and_is_not_moved():
    """It may be a claude about to start (a tab opened a moment ago): only the shells go to the zone."""
    assert settle(["U", "A"], {"U": None, "A": NW}) == (["U", "A"], [])


def test_the_focused_shell_waits_for_the_focus_to_leave_and_the_others_go():
    blocks = {"S1": SHELL, "S2": SHELL, "A": NW}
    assert settle(["S1", "S2", "A"], blocks, focused="S1") == (["S1", "A", "S2"], ["S2"])
    assert settle(["S1", "A", "S2"], blocks, focused="S2") == (["A", "S1", "S2"], ["S1"])


def test_a_tab_is_a_shell_once_it_has_read_no_session_for_the_grace():
    lost, shells = no_session({}, {"A": board("idle"), "S": None}, 1000)
    assert (lost, shells) == ({"S": 1000}, set())
    lost, shells = no_session(lost, {"A": board("idle"), "S": None}, 1000 + SHELL_GRACE_MS - 1)
    assert (lost, shells) == ({"S": 1000}, set())
    assert no_session(lost, {"A": board("idle"), "S": None}, 1000 + SHELL_GRACE_MS) == ({"S": 1000}, {"S"})


def test_a_session_that_reads_again_starts_the_grace_anew_and_a_closed_tab_is_forgotten():
    lost = {"S": 1000, "G": 1000}
    lost, shells = no_session(lost, {"S": board("idle")}, 1000 + SHELL_GRACE_MS)
    assert (lost, shells) == ({}, set())
    assert no_session(lost, {"S": None}, 20000) == ({"S": 20000}, set())


def test_a_tab_with_no_block_is_never_an_anchor_and_keeps_its_place():
    blocks = {"A": NW, "S": None, "C": WK, "X": WK}
    assert place(["A", "S", "C", "X"], blocks, "X", NW) == ["A", "S", "X", "C"]


def test_in_a_bar_out_of_order_only_the_working_tabs_are_anchors():
    """A not-working tab stranded right of the working ones (a tab opened there, say) is no anchor either way: a tab
    that starts working lands after the last working tab, one that stops right before the first."""
    blocks = {"A": NW, "C": WK, "Z": NW, "X": NW}
    assert place(["X", "A", "C", "Z"], blocks, "X", WK) == ["A", "C", "X", "Z"]
    assert place(["A", "C", "Z", "X"], {**blocks, "X": WK}, "X", NW) == ["A", "X", "C", "Z"]


# ---- one pass's plan --------------------------------------------------------------------------------------------


def test_the_first_pass_records_every_tab_and_moves_none_even_out_of_order():
    boards = {"B": board("busy"), "W": board("waiting"), "S": None}
    order, record, moves = plan(["B", "W", "S"], boards, {}, None)
    assert (order, moves) == (["B", "W", "S"], [])
    assert record == {"B": WK, "W": NW, "S": None}


def test_a_tab_that_stops_working_goes_before_the_first_working_tab():
    placed = {"W": NW, "I": NW, "B1": WK, "B2": WK}
    boards = {"W": board("waiting", 1), "I": board("idle", 2), "B1": board("busy", 3), "B2": board("waiting", 9)}
    order, record, moves = plan(["W", "I", "B1", "B2"], boards, placed, None)
    assert order == ["W", "I", "B2", "B1"]
    assert moves == [("B2", NW)]
    assert record["B2"] == NW


def test_the_first_tab_to_stop_working_goes_before_the_working_ones_and_a_shell_left_of_them_stays():
    placed = {"S": None, "B1": WK, "B2": WK}
    order, _, moves = plan(["S", "B1", "B2"], {"S": None, "B1": board("busy"), "B2": board("idle", 9)}, placed, None)
    assert order == ["S", "B2", "B1"]
    assert moves == [("B2", NW)]


def test_a_tab_that_stops_working_does_not_follow_a_new_tab_opened_at_the_right_end():
    """N opened right of the working tabs since the last pass (recorded where it opened, not working): B2 lands
    against the working block, not after N."""
    placed = {"W": NW, "B1": WK, "B2": WK}
    boards = {"W": board("waiting"), "B1": board("busy"), "B2": board("idle", 9), "N": board("idle")}
    order, record, moves = plan(["W", "B1", "B2", "N"], boards, placed, None)
    assert order == ["W", "B2", "B1", "N"]
    assert moves == [("B2", NW)]
    assert record["N"] == NW


def test_a_tab_that_starts_working_goes_after_the_last_working_tab_and_a_shell_after_it_stays():
    placed = {"I1": NW, "I2": NW, "B": WK, "S": None}
    boards = {"I1": board("busy", 5), "I2": board("idle"), "B": board("busy"), "S": None}
    order, _, moves = plan(["I1", "I2", "B", "S"], boards, placed, None)
    assert order == ["I2", "B", "I1", "S"]
    assert moves == [("I1", WK)]


def test_the_first_tab_to_start_working_goes_after_the_last_tab_with_a_session_not_past_the_shells():
    """The task's repro: a shell opened at the right end, then a tab starts working with none working. It went to the
    right end, past the shell, and left the shell left of a Claude tab."""
    placed = {"I1": NW, "I2": NW, "S": SHELL}
    order, _, moves = plan(["I1", "I2", "S"], {"I1": board("busy", 5), "I2": board("idle"), "S": None}, placed, "I1")
    assert order == ["I2", "I1", "S"]
    assert moves == [("I1", WK)]


@pytest.mark.parametrize("after", ["waiting", "idle", "finished"])
def test_a_change_inside_the_not_working_block_moves_nothing(after):
    placed = {"A": NW, "B": NW, "C": WK}
    boards = {"A": board(after, 99), "B": board("idle", 1), "C": board("busy")}
    order, _, moves = plan(["A", "B", "C"], boards, placed, None)
    assert (order, moves) == (["A", "B", "C"], [])


def test_the_order_set_by_hand_is_kept_while_no_block_changes():
    placed = {"A": WK, "B": NW}
    order, _, moves = plan(["A", "B"], {"A": board("busy"), "B": board("waiting")}, placed, None)
    assert (order, moves) == (["A", "B"], [])


def test_the_focused_tab_that_stops_working_moves_once_the_focus_leaves():
    placed = {"W": NW, "B": WK, "F": WK}
    boards = {"W": board("waiting"), "B": board("busy"), "F": board("idle", 7)}
    order, record, moves = plan(["W", "B", "F"], boards, placed, "F")
    assert (order, moves) == (["W", "B", "F"], [])
    assert record["F"] == WK
    order, record, moves = plan(order, boards, record, "B")
    assert order == ["W", "F", "B"]
    assert moves == [("F", NW)]


def test_the_focused_tab_that_stopped_working_anchors_by_its_old_block_while_another_moves():
    """F went idle under the focus: until the focus leaves it stands in the working block, so A goes after W."""
    placed = {"W": NW, "F": WK, "B": WK, "A": WK}
    boards = {"W": board("waiting"), "F": board("idle", 1), "B": board("busy"), "A": board("idle", 3)}
    order, record, moves = plan(["W", "F", "B", "A"], boards, placed, "F")
    assert order == ["W", "A", "F", "B"]
    assert moves == [("A", NW)]
    assert record["F"] == WK


def test_the_focused_tab_that_starts_working_moves_at_once():
    """The user sent F a message: F goes after the rightmost working tab now, not once the focus leaves."""
    placed = {"F": NW, "W": NW, "B": WK}
    boards = {"F": board("busy", 7), "W": board("waiting"), "B": board("busy")}
    order, record, moves = plan(["F", "W", "B"], boards, placed, "F")
    assert (order, moves) == (["W", "B", "F"], [("F", WK)])
    assert record["F"] == WK


def test_a_tab_that_reads_no_session_keeps_its_block_until_it_is_a_shell():
    """A session file half written, a pane just opened: one pass of no session is no session ending."""
    placed = {"A": NW, "B": WK}
    order, record, moves = plan(["A", "B"], {"A": None, "B": board("busy")}, placed, None)
    assert (order, moves) == (["A", "B"], [])
    assert record == {"A": NW, "B": WK}


def test_a_tab_whose_session_ended_goes_to_the_shells_right_of_the_last_tab_with_a_session():
    """The task's second repro: B's claude exits among the Claude tabs, and B stays there, left of the ones after."""
    placed = {"A": NW, "B": NW, "C": WK}
    boards = {"A": board("idle"), "B": None, "C": board("busy")}
    order, record, moves = plan(["A", "B", "C"], boards, placed, None, shells={"B"})
    assert order == ["A", "C", "B"]
    assert moves == [("B", SHELL)]
    assert record == {"A": NW, "B": SHELL, "C": WK}


def test_a_shell_already_right_of_every_tab_with_a_session_does_not_move_when_it_is_recorded():
    placed = {"A": NW, "C": WK, "B": NW}
    order, record, moves = plan(["A", "C", "B"], {"A": board("idle"), "C": board("busy"), "B": None}, placed, None,
                                shells={"B"})
    assert (order, moves) == (["A", "C", "B"], [])
    assert record["B"] == SHELL


def test_a_shell_left_of_a_tab_with_a_session_is_moved_whatever_put_it_there():
    """The repair: a hand-dragged shell, a bar from before the rule, the watcher starting on one."""
    boards = {"S": None, "A": board("idle"), "B": board("busy")}
    order, record, moves = plan(["S", "A", "B"], boards, {"S": SHELL, "A": NW, "B": WK}, None, shells={"S"})
    assert order == ["A", "B", "S"]
    assert moves == [("S", SHELL)]
    assert plan(order, boards, record, None, shells={"S"})[2] == []  # settled: the next pass moves nothing


def test_a_tab_seen_first_with_no_session_is_a_shell_after_the_grace_and_goes_right_then():
    boards = {"S": None, "A": board("idle")}
    order, record, moves = plan(["S", "A"], boards, {}, None)
    assert (order, moves, record) == (["S", "A"], [], {"S": None, "A": NW})
    order, record, moves = plan(order, boards, record, None, shells={"S"})
    assert (order, moves, record) == (["A", "S"], [("S", SHELL)], {"S": SHELL, "A": NW})


def test_the_focused_shell_left_of_a_tab_with_a_session_moves_once_the_focus_leaves_it():
    boards = {"S": None, "A": board("idle")}
    placed = {"S": SHELL, "A": NW}
    order, record, moves = plan(["S", "A"], boards, placed, "S", shells={"S"})
    assert (order, moves) == (["S", "A"], [])
    assert plan(order, boards, record, "A", shells={"S"})[0] == ["A", "S"]


@pytest.mark.parametrize("before", [None, SHELL])
@pytest.mark.parametrize("status, expected", [("idle", ["B", "X", "C", "S"]), ("waiting", ["B", "X", "C", "S"]),
                                              ("busy", ["B", "C", "X", "S"])])
def test_a_tab_whose_session_starts_goes_into_its_block_not_where_it_opened(before, status, expected):
    """A new tab opens at the bar's end, right of the shells, and its claude starts there: it joins its block."""
    placed = {"B": NW, "C": WK, "S": SHELL, "X": before}
    boards = {"B": board("idle"), "C": board("busy"), "S": None, "X": board(status, 4)}
    order, record, moves = plan(["B", "C", "S", "X"], boards, placed, None, shells={"S"})
    assert order == expected
    assert moves == [("X", block(board(status)))]
    assert record["X"] == block(board(status))


def test_a_tab_whose_session_starts_with_no_tab_working_goes_after_the_last_tab_with_a_session():
    placed = {"B": NW, "S": SHELL, "X": None}
    order, _, moves = plan(["B", "S", "X"], {"B": board("idle"), "S": None, "X": board("idle", 4)}, placed, None,
                           shells={"S"})
    assert (order, moves) == (["B", "X", "S"], [("X", NOT_WORKING)])


def test_the_focused_tab_whose_session_starts_idle_stays_until_the_focus_leaves_but_a_busy_one_moves_at_once():
    placed = {"B": NW, "C": WK, "X": SHELL}
    idle = {"B": board("idle"), "C": board("busy"), "X": board("idle", 4)}
    order, record, moves = plan(["X", "B", "C"], idle, placed, "X", shells=())
    assert (order, moves) == (["X", "B", "C"], [])
    assert plan(order, idle, record, "B")[0] == ["B", "X", "C"]
    busy = {**idle, "X": board("busy", 4)}
    assert plan(["X", "B", "C"], busy, placed, "X")[0] == ["B", "C", "X"]


def test_a_tab_seen_first_with_a_session_is_recorded_where_it_stands_even_right_of_the_shells():
    """The watcher starting, or a window just flagged: nothing is reshuffled but the shells (the grace first)."""
    order, record, moves = plan(["S", "N"], {"S": None, "N": board("idle")}, {}, None)
    assert (order, moves, record) == (["S", "N"], [], {"S": None, "N": NW})


def test_a_tab_opened_since_the_last_pass_is_recorded_where_it_opened():
    placed = {"A": NW}
    order, record, moves = plan(["N", "A"], {"N": board("busy"), "A": board("idle")}, placed, None)
    assert (order, moves) == (["N", "A"], [])
    assert record["N"] == WK


def test_several_changes_in_one_pass_go_oldest_status_first():
    placed = {"X": NW, "A": NW, "B": WK, "C": WK, "D": WK}
    boards = {"X": board("waiting"), "A": board("idle"), "B": board("idle", 100), "C": board("waiting", 50),
              "D": board("busy")}
    order, _, moves = plan(["X", "A", "D", "B", "C"], boards, placed, None)
    assert order == ["X", "A", "C", "B", "D"]
    assert moves == [("C", NW), ("B", NW)]


def test_a_changed_tab_already_in_place_is_recorded_without_a_move():
    placed = {"A": WK, "B": WK}
    order, record, moves = plan(["A", "B"], {"A": board("waiting", 1), "B": board("busy")}, placed, None)
    assert order == ["A", "B"]
    assert moves == [("A", NW)]
    assert record["A"] == NW


# ---- the passes, on fakes of the iTerm2 objects -----------------------------------------------------------------


class FakeSession:
    def __init__(self, session_id, tty):
        self.session_id = session_id
        self.tty = tty
        self.reads = 0

    async def async_get_variable(self, name):
        assert name == "tty"
        self.reads += 1
        return self.tty


class FakeTab:
    def __init__(self, tab_id, *ttys):
        self.tab_id = tab_id
        self.sessions: list = [FakeSession(f"{tab_id}.{i}", tty) for i, tty in enumerate(ttys)]
        self.minimized_sessions: list = []  # what iTerm2 hides from `sessions` while another pane is maximized
        self.activations: list = []
        self.fail = None

    @property
    def all_sessions(self):
        return self.sessions + self.minimized_sessions

    def maximize(self, session):
        """iTerm2's "Maximize Active Pane": only `session` is listed in `sessions`, the others are minimized."""
        self.minimized_sessions = [s for s in self.all_sessions if s is not session]
        self.sessions = [session]

    def restore(self):
        self.sessions, self.minimized_sessions = self.all_sessions, []

    async def async_activate(self, **kwargs):
        if self.fail:
            raise self.fail
        self.activations.append(kwargs)


class FakeWindow:
    def __init__(self, window_id, tabs, mode="manual", current=None):
        self.window_id = window_id
        self.tabs = list(tabs)
        self.variables = {} if mode is None else {"user.faustiMode": mode}
        self.current_tab = current
        self.calls = []
        self.fail = None
        self.raises = 0  # Window.async_activate: the window made key and ordered front
        self.raise_fail = None

    async def async_get_variable(self, name):
        return self.variables.get(name)

    async def async_activate(self):
        if self.raise_fail:
            raise self.raise_fail
        self.raises += 1

    async def async_set_tabs(self, tabs):
        tabs = list(tabs)
        if self.fail:
            raise self.fail
        assert sorted(t.tab_id for t in tabs) == sorted(t.tab_id for t in self.tabs), "every tab, each once"
        self.calls.append([t.tab_id for t in tabs])
        self.tabs = tabs


class FakeApp:
    """No `async_refresh`: a pass fetches no layout, the real `App` keeps itself current."""

    def __init__(self, *windows, active=True, key="w9"):
        self.terminal_windows = list(windows)
        self.app_active = active  # iTerm2 is the app in front; the library keeps it from focus notifications
        self.current_terminal_window_id = key  # its key window: by default one the tests never flag
        self.activations: list = []

    async def async_activate(self, **kwargs):
        self.activations.append(kwargs)


PS = {pid: Process(f"ttys0{pid}", "S+", STARTED) for pid in (11, 12, 13, 14)}


class Idle:
    """Seconds since the last key or click, as the tests set it; counts how often the watcher asked."""

    def __init__(self, seconds=None):
        self.seconds = seconds
        self.asked = 0

    def __call__(self):
        self.asked += 1
        if self.seconds is None:
            pytest.fail("the idle time was read while no raise waited and no turn ended under a shell")
        return self.seconds


def tab(tab_id, pid):
    return FakeTab(tab_id, f"/dev/ttys0{pid}")


def watcher(tmp_path, app, ps=PS, **kwargs):
    async def read_ps():
        return ps

    logged = []
    kwargs.setdefault("config", tmp_path / "config" / "fausti.json")  # never the user's own: none, so `window`
    kwargs.setdefault("idle", Idle())
    return Watcher(app, tmp_path, log=logged.append, read_ps=read_ps, **kwargs), logged


def run(the_watcher):
    asyncio.run(the_watcher.async_pass())


def ids(window):
    return [t.tab_id for t in window.tabs]


@pytest.fixture
def three(tmp_path):
    """A flagged window: A waiting, B idle, C busy; each tab one pane, pids 11 to 13."""
    for pid, status in ((11, "waiting"), (12, "idle"), (13, "busy")):
        write_session(tmp_path, pid, status, pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13)])
    return window


def test_a_pass_moves_the_changed_tab_with_every_tab_once_and_logs_it(tmp_path, three):
    the_watcher, logged = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    assert three.calls == []
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    assert three.calls == [["A", "C", "B"]]
    assert logged == ["w1: B to working: A C B"]


@pytest.mark.parametrize("mode", [None, "off", "on"])
def test_a_window_not_flagged_manual_or_auto_is_never_touched(tmp_path, three, mode):
    three.variables = {} if mode is None else {"user.faustiMode": mode}
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    assert three.calls == []
    assert all(s.reads == 0 for t in three.tabs for s in t.sessions)


class FakePainter:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    async def async_paint(self, windows):
        self.calls.append([(window.window_id, mode) for window, mode in windows])
        if self.fail:
            raise self.fail


def test_each_pass_paints_every_windows_mode_off_ones_too_so_a_window_turned_off_gets_its_colour_back(tmp_path, three):
    other = FakeWindow("w2", [tab("D", 14)], mode=None)
    painter = FakePainter()
    the_watcher, _ = watcher(tmp_path, FakeApp(three, other), painter=painter)
    run(the_watcher)
    three.variables["user.faustiMode"] = "off"
    run(the_watcher)
    assert painter.calls == [[("w1", "manual"), ("w2", "off")], [("w1", "off"), ("w2", "off")]]


def test_the_painter_sees_only_the_window_the_watcher_is_limited_to(tmp_path, three):
    painter = FakePainter()
    the_watcher, _ = watcher(tmp_path, FakeApp(three, FakeWindow("w2", [tab("D", 14)])), only_window="w2",
                             painter=painter)
    run(the_watcher)
    assert painter.calls == [[("w2", "manual")]]


def test_a_painter_that_fails_is_logged_and_the_tabs_are_ordered_all_the_same(tmp_path, three):
    the_watcher, logged = watcher(tmp_path, FakeApp(three), painter=FakePainter(RuntimeError("no profile")))
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    assert three.calls == [["A", "C", "B"]]
    assert logged[0].startswith("status bar colour failed:\n") and "RuntimeError: no profile" in logged[0]
    assert logged[-1] == "w1: B to working: A C B"


def test_auto_is_ordered_like_manual(tmp_path, three):
    three.variables = {"user.faustiMode": "auto"}
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    assert ids(three) == ["A", "C", "B"]


def test_a_window_still_flagged_with_the_old_name_is_ordered_as_manual_not_left_off(tmp_path, three):
    three.variables = {"user.faustiMode": "semi"}
    painter = FakePainter()
    the_watcher, _ = watcher(tmp_path, FakeApp(three), painter=painter)
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    assert ids(three) == ["A", "C", "B"]
    assert painter.calls[0] == [("w1", "manual")]


# ---- the focus: the first board in both modes, any turn end in auto ---------------------------------------------


@pytest.mark.parametrize("now", ["idle", "waiting", "shell"])
def test_the_first_tab_to_stop_working_takes_the_focus(now):
    seen = {"A": rank("busy"), "B": rank("busy"), "C": rank("busy")}
    boards = {"A": board(fausti_watch.STATUS_QUEUE[now], 50), "B": board("busy"), "C": board("busy"), "S": None}
    assert jump(seen, boards, "C") == "A"


def test_a_turn_that_ends_idle_takes_the_focus_with_a_tab_already_not_working():
    seen = {"A": rank("busy"), "B": rank("idle"), "C": rank("busy")}
    assert jump(seen, {"A": board("idle", 50), "B": board("idle", 10), "C": board("busy")}, "C") == "A"


def test_a_session_that_starts_idle_is_a_tab_not_working():
    seen = {"A": rank("busy"), "N": None, "C": rank("busy")}
    assert jump(seen, {"A": board("waiting", 50), "N": board("idle", 40), "C": board("busy")}, "C") is None


def test_of_two_first_boards_in_one_pass_the_oldest_takes_the_focus():
    seen = {"A": rank("busy"), "B": rank("busy"), "C": rank("busy")}
    boards = {"A": board("idle", 90), "B": board("waiting", 40), "C": board("busy")}
    assert jump(seen, boards, "C") == "B"


def test_a_finished_turn_in_its_grace_is_no_board_yet():
    """Pending A may be a /done session about to close: B, the next to stop working, is the first board."""
    seen = {"A": rank("finished"), "B": rank("busy"), "C": rank("busy")}
    boards = {"A": board("finished", 50), "B": board("waiting", 60), "C": board("busy")}
    assert jump(seen, boards, "C", {"A"}, 60) == "B"


def test_a_ripe_finished_turn_takes_the_focus_with_a_tab_already_not_working():
    seen = {"A": rank("finished"), "B": rank("idle"), "C": rank("busy")}
    boards = {"A": board("finished", 50), "B": board("idle", 10), "C": board("busy")}
    assert jump(seen, boards, "C", {"A"}, 50 + FINISHED_GRACE_MS) == "A"


def test_a_pending_tab_is_ripe_once_its_finished_board_is_as_old_as_the_grace():
    boards = {"A": board("finished", 50), "B": board("finished", 60), "D": board("idle", 0)}
    assert ripe({"A", "B", "D", "gone"}, boards, 50 + FINISHED_GRACE_MS) == {"A"}


def test_jump_names_a_tab_whose_turn_ended_while_the_focused_tab_is_busy():
    seen = {"A": rank("busy"), "B": rank("busy"), "C": rank("busy")}
    now = {"A": board("idle", 50), "B": board("busy"), "C": board("busy")}
    assert jump(seen, now, "C") == "A"


@pytest.mark.parametrize("before", ["busy", "waiting"])
def test_a_turn_ends_from_busy_or_waiting(before):
    assert jump({"A": rank(before), "C": rank("busy")}, {"A": board("idle", 50), "C": board("busy")}, "C") == "A"


@pytest.mark.parametrize("focused", ["idle", "waiting", "finished", None])
def test_no_jump_unless_the_focused_tab_is_busy(focused):
    now = {"A": board("idle", 50), "C": None if focused is None else board(focused)}
    assert jump({"A": rank("busy"), "C": rank("busy")}, now, "C") is None


def test_no_jump_with_no_focused_tab():
    assert jump({"A": rank("busy")}, {"A": board("idle", 50)}, None) is None


@pytest.mark.parametrize("before", ["busy", "waiting"])
def test_with_shell_a_turn_that_ends_takes_the_focus_from_a_tab_with_no_session(before):
    seen = {"A": rank(before), "B": rank("idle"), "S": None}
    assert jump(seen, {"A": board("idle", 50), "B": board("idle"), "S": None}, "S", shell=True) == "A"


def test_with_shell_the_first_tab_to_stop_working_takes_the_focus_from_a_tab_with_no_session():
    seen = {"A": rank("busy"), "B": rank("busy"), "S": None}
    assert jump(seen, {"A": board("waiting", 50), "B": board("busy"), "S": None}, "S", shell=True) == "A"


def test_with_shell_a_tab_with_no_session_takes_no_focus_without_a_turn_end():
    seen = {"A": rank("idle"), "B": rank("busy"), "N": None, "S": None}
    boards = {"A": board("idle", 50), "B": board("busy"), "N": board("idle", 60), "S": None}
    assert jump(seen, boards, "S", shell=True) is None, "N's session just started"


@pytest.mark.parametrize("focused", ["idle", "waiting", "finished"])
def test_with_shell_a_claude_tab_not_busy_still_takes_no_jump(focused):
    now = {"A": board("idle", 50), "C": board(focused)}
    assert jump({"A": rank("busy"), "C": rank("busy")}, now, "C", shell=True) is None


def test_with_shell_a_focused_tab_with_a_board_or_none_jumps_as_without():
    seen = {"A": rank("busy"), "C": rank("busy")}
    now = {"A": board("idle", 50), "C": board("busy")}
    assert jump(seen, now, "C", shell=True) == jump(seen, now, "C") == "A"
    assert jump(seen, now, None, shell=True) is None
    assert jump(seen, now, "gone", shell=True) is None, "a tab the boards do not name is not a shell"


def test_with_shell_a_finished_turn_takes_no_focus_since_nothing_is_pending_under_a_shell():
    seen = {"A": rank("busy"), "S": None}
    boards = {"A": board("finished", 50), "S": None}
    assert pending_finished(seen, boards, "S", ()) == set()
    assert jump(seen, boards, "S", set(), 50 + FINISHED_GRACE_MS, shell=True) is None


@pytest.mark.parametrize("before", ["idle", "finished", None, "missing"])
def test_only_a_tab_that_was_mid_turn_takes_the_focus(before):
    """None: a session that just started (a tab ,mtA opened behind); missing: a tab seen for the first time."""
    seen = {"C": rank("busy")} | ({} if before == "missing" else {"A": None if before is None else rank(before)})
    assert jump(seen, {"A": board("idle", 50), "C": board("busy")}, "C") is None


@pytest.mark.parametrize("now", ["waiting", "busy"])
def test_a_turn_that_does_not_end_takes_no_focus_from_auto_with_a_tab_already_not_working(now):
    seen = {"A": rank("busy"), "B": rank("idle"), "C": rank("busy")}
    assert jump(seen, {"A": board(now, 50), "B": board("idle"), "C": board("busy")}, "C") is None


def test_a_turn_that_ends_finished_takes_the_focus_once_its_grace_is_over():
    seen, now = {"A": rank("busy"), "C": rank("busy")}, {"A": board("finished", 50), "C": board("busy")}
    assert jump(seen, now, "C", {"A"}, 50 + FINISHED_GRACE_MS) == "A"
    assert jump(seen, now, "C", {"A"}, 50 + FINISHED_GRACE_MS - 1) is None, "a /done session closes meanwhile"
    assert jump(seen, now, "C", set(), 50 + FINISHED_GRACE_MS) is None, "only a pending one"


def test_a_turn_that_ends_finished_is_pending_while_the_focus_stays_busy():
    seen = {"A": rank("busy"), "B": rank("waiting"), "C": rank("busy")}
    now = {"A": board("finished", 50), "B": board("finished", 60), "C": board("busy")}
    assert pending_finished(seen, now, "C", set()) == {"A", "B"}
    later = {"A": rank("finished"), "B": rank("finished"), "C": rank("busy")}
    assert pending_finished(later, now, "C", {"A"}) == {"A"}, "still finished, still pending"


@pytest.mark.parametrize("before", ["idle", "finished", None, "missing"])
def test_only_a_turn_that_ends_finished_is_pending(before):
    """idle then finished: the task closed while the board waited for the user, no turn ended."""
    seen = {"C": rank("busy")} | ({} if before == "missing" else {"A": None if before is None else rank(before)})
    assert pending_finished(seen, {"A": board("finished", 50), "C": board("busy")}, "C", set()) == set()


@pytest.mark.parametrize("now", ["idle", "busy", None, "gone"])
def test_a_pending_tab_whose_board_leaves_finished_is_dropped(now):
    """None: its claude no longer runs (a /done close); gone: its tab closed."""
    boards = {"C": board("busy")} | ({} if now == "gone" else {"A": None if now is None else board(now, 50)})
    assert pending_finished({"A": rank("finished"), "C": rank("busy")}, boards, "C", {"A"}) == set()


@pytest.mark.parametrize("focused", ["idle", "waiting", "finished", None])
def test_nothing_is_pending_while_the_focused_tab_is_not_busy(focused):
    now = {"A": board("finished", 50), "C": None if focused is None else board(focused)}
    assert pending_finished({"A": rank("busy"), "C": rank("busy")}, now, "C", {"A"}) == set()


def test_of_two_turns_ended_the_oldest_status_takes_the_focus():
    seen = {"A": rank("busy"), "B": rank("busy"), "C": rank("busy")}
    assert jump(seen, {"A": board("idle", 90), "B": board("idle", 40), "C": board("busy")}, "C") == "B"


# ---- the focus once the user plays: the leftmost board, auto only -----------------------------------------------


@pytest.mark.parametrize("before", ["idle", "waiting", "finished"])
def test_head_is_the_leftmost_board_not_working_once_the_focused_tab_starts_working(before):
    """S is a shell (no session): no board. B is left of A in the bar, though A's status is older."""
    seen = {"S": None, "B": rank("idle"), "A": rank("waiting"), "D": rank("busy"), "C": rank(before)}
    boards = {"S": None, "A": board("waiting", 10), "B": board("idle", 90), "D": board("busy"), "C": board("busy", 99)}
    assert head(["S", "B", "A", "D", "C"], seen, boards, "C") == "B"


@pytest.mark.parametrize("before", ["busy", None, "missing"])
def test_no_head_unless_the_focused_tab_was_not_working_at_the_last_pass(before):
    """busy: the user did not play it; None: its session just started; missing: a tab seen for the first time."""
    seen = {"A": rank("idle")} | ({} if before == "missing" else {"C": None if before is None else rank(before)})
    assert head(["A", "C"], seen, {"A": board("idle"), "C": board("busy", 50)}, "C") is None


@pytest.mark.parametrize("focused", ["idle", "waiting", "finished", None])
def test_no_head_unless_the_focused_tab_is_busy_now(focused):
    boards = {"A": board("idle"), "C": None if focused is None else board(focused, 50)}
    assert head(["A", "C"], {"A": rank("idle"), "C": rank("idle")}, boards, "C") is None


def test_no_head_with_no_focused_tab_or_no_other_board_not_working():
    seen = {"A": rank("busy"), "S": None, "C": rank("idle")}
    boards = {"A": board("busy"), "S": None, "C": board("busy", 50)}
    assert head(["A", "S", "C"], seen, boards, "C") is None, "a shell is no board, a busy tab no move to make"
    assert head(["A", "S", "C"], seen, boards, None) is None


def test_head_skips_a_finished_board_in_its_grace():
    """A may be a /done session about to close; once its grace is over it is a board like any other."""
    seen = {"A": rank("finished"), "B": rank("idle"), "C": rank("idle")}
    boards = {"A": board("finished", 50), "B": board("idle", 10), "C": board("busy", 60)}
    assert head(["A", "B", "C"], seen, boards, "C", 50 + FINISHED_GRACE_MS - 1) == "B"
    assert head(["A", "B", "C"], seen, boards, "C", 50 + FINISHED_GRACE_MS) == "A"


def test_leftmost_is_the_first_board_not_working_past_shells_busy_tabs_and_a_finished_board_in_its_grace():
    order = ["S", "D", "F", "B", "A"]
    boards = {"S": None, "D": board("busy"), "F": board("finished", 50), "B": board("idle", 90),
              "A": board("waiting", 10)}
    assert leftmost(order, boards, 50 + FINISHED_GRACE_MS - 1) == "B"
    assert leftmost(order, boards, 50 + FINISHED_GRACE_MS) == "F"
    assert leftmost(["S", "D"], boards) is None


@pytest.mark.parametrize("focused", ["D", None])
def test_closed_focus_is_the_leftmost_board_once_the_last_focused_tab_is_gone(focused):
    """C had the focus and closed; iTerm2 selected D, or still names C selected (None) until its notification."""
    boards = {"S": None, "B": board("idle", 90), "A": board("waiting", 10), "D": board("busy")}
    assert closed_focus(["S", "B", "A", "D"], boards, "C", focused) == "B"


@pytest.mark.parametrize("last", [None, "D"])
def test_no_closed_focus_on_a_first_pass_or_while_the_last_focused_tab_is_open(last):
    """None: no pass recorded a focus yet; D: still open, so whichever tab closed closed behind the focus."""
    assert closed_focus(["B", "D"], {"B": board("idle"), "D": board("busy")}, last, "D") is None


def test_no_closed_focus_when_iterm2_picked_the_close_target():
    assert closed_focus(["B", "D"], {"B": board("idle"), "D": board("busy")}, "C", "B") is None
    assert closed_focus(["S", "D"], {"S": None, "D": board("busy")}, "C", "S") is None, "no board: the first tab"


@pytest.mark.parametrize("focused", ["D", None])
def test_closed_focus_is_the_first_tab_once_no_board_is_left(focused):
    """C, the rightmost, closed with every other tab busy or a shell: iTerm2 picked D, its left neighbour, and its late
    pick of the first tab does not always come."""
    assert closed_focus(["S", "A", "D"], {"S": None, "A": board("busy"), "D": board("busy")}, "C", focused) == "S"
    assert closed_focus(["A", "D"], {"A": board("busy"), "D": board("busy")}, "C", focused) == "A"


def test_close_target_skips_a_finished_board_in_its_grace_and_is_none_for_an_empty_bar():
    boards = {"F": board("finished", 50), "A": board("busy"), "D": board("busy")}
    assert close_target(["F", "A", "D"], boards, 50 + FINISHED_GRACE_MS - 1) == "A"
    assert close_target(["F", "A", "D"], boards, 50 + FINISHED_GRACE_MS) == "F", "out of its grace, a board"
    assert close_target([], {}) is None


@pytest.mark.parametrize("focused", ["D", "S", None])
def test_closed_again_is_the_close_target_once_iterm2_moved_the_focus_off_it(focused):
    """iTerm2's late pick after a close: D (busy), S (a shell) or none known yet."""
    boards = {"S": None, "B": board("idle", 90), "D": board("busy")}
    assert closed_again(["S", "B", "D"], boards, "B", focused) == "B"


def test_no_closed_again_without_a_close_while_it_holds_or_once_it_is_no_longer_the_leftmost_board():
    boards = {"A": board("waiting", 10), "B": board("idle", 90), "D": board("busy")}
    assert closed_again(["A", "B", "D"], boards, None, "D") is None
    assert closed_again(["A", "B", "D"], boards, "A", "A") is None
    assert closed_again(["A", "B", "D"], boards, "B", "D") is None, "A is the leftmost board now"
    assert closed_again(["B", "D"], boards, "A", "D") is None, "A closed"
    assert closed_again(["B", "D", "A"], {**boards, "A": board("busy")}, "A", "D") is None, "A works"


def test_closed_again_is_the_first_tab_with_no_board_left_until_a_board_appears():
    busy = {"A": board("busy"), "B": board("busy"), "D": board("busy")}
    assert closed_again(["A", "B", "D"], busy, "A", "D") == "A"
    assert closed_again(["A", "B", "D"], busy, "A", "D", only_from="B") is None, "the focus is not on the late pick's"
    assert closed_again(["A", "B", "D"], {**busy, "B": board("idle", 90)}, "A", "D") is None, "B is a board now"


def test_closed_again_after_the_first_look_acts_only_on_the_tab_iterm2s_late_pick_selects():
    """S, the bar's first tab (a shell), is where the late pick goes; D is somewhere the user went."""
    boards = {"S": None, "B": board("idle", 90), "D": board("busy")}
    assert closed_again(["S", "B", "D"], boards, "B", "S", only_from="S") == "B"
    assert closed_again(["S", "B", "D"], boards, "B", "D", only_from="S") is None, "a hand pick is left alone"
    assert closed_again(["S", "B", "D"], boards, "B", None, only_from="S") is None
    assert closed_again(["S", "B", "D"], boards, "B", "B", only_from="S") is None, "held"


@pytest.fixture
def auto(tmp_path):
    """A window flagged auto, its three tabs busy (pids 11 to 13), the focus on C."""
    for pid in (11, 12, 13):
        write_session(tmp_path, pid, "busy", pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13)], mode="auto")
    window.current_tab = window.tabs[2]
    return window


def activated(window):
    return {t.tab_id: t.activations for t in window.tabs if t.activations}


def test_auto_selects_a_tab_whose_turn_ends_without_raising_the_window(tmp_path, auto):
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged == ["w1: B to not-working: B A C", "w1: auto: focus to B, its turn ended while C was busy"]
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}, "one jump per turn ended"


def test_auto_selects_the_first_tab_to_stop_working_for_a_prompt(tmp_path, auto):
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 12, "waiting", 50)
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged == ["w1: B to not-working: B A C", "w1: auto: focus to B, its turn ended while C was busy"]


def test_auto_still_selects_the_tab_whose_turn_ends_when_a_stray_shell_goes_right_in_the_same_pass(tmp_path, auto):
    """The shells' zone changes `plan`'s record (no-session where there was none), not the boards `jump` reads: B's
    turn ends in the pass that the shell, left of the Claude tabs, has read no session for the grace."""
    auto.tabs.insert(0, FakeTab("S", "/dev/ttys099"))
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), clock=clock)
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert ids(auto) == ["B", "A", "C", "S"]
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged == ["w1: B to not-working, S to no-session: B A C S",
                      "w1: auto: focus to B, its turn ended while C was busy"]
    passes(the_watcher, clock, 1.3)
    assert activated(auto) == {"B": [{"order_window_front": False}]} and auto.calls == [["B", "A", "C", "S"]]


def with_shell(window):
    """`window` with a fourth tab, S, a shell (no session on its tty), selected."""
    shell = FakeTab("S", "/dev/ttys099")
    window.tabs.append(shell)
    window.current_tab = shell
    return window


@pytest.mark.parametrize("now", ["idle", "waiting"])
def test_auto_selects_a_tab_whose_turn_ends_while_the_user_is_not_active_in_a_shell(tmp_path, auto, now):
    with_shell(auto)
    idle = Idle(45.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=idle)
    run(the_watcher)
    run(the_watcher)
    assert idle.asked == 0, "no turn ended: the idle time is not read"
    write_session(tmp_path, 12, now, 50)
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert idle.asked == 1
    assert logged == ["w1: B to not-working: B A C S",
                      "w1: auto: focus to B, its turn ended while S had no session, 45 s without input"]


def test_a_shell_is_left_only_after_a_longer_pause_than_the_raise_waits_for():
    assert fausti.SHELL_PAUSE_SECONDS > fausti.PAUSE_SECONDS


@pytest.mark.parametrize("seconds", [fausti.PAUSE_SECONDS, 12.0, fausti.SHELL_PAUSE_SECONDS - 0.5])
def test_a_turn_that_ends_in_the_pause_a_claude_tab_would_not_wait_for_takes_no_focus_from_a_shell(tmp_path, auto,
                                                                                                    seconds):
    with_shell(auto)
    idle, clock = Idle(seconds), Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=idle, clock=clock)
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}
    assert logged[-1] == ("w1: auto: no focus to B, its turn ended while S had no session but a key or click came "
                          f"{seconds:.0f} s before")
    idle.seconds = 600.0
    passes(the_watcher, clock, 1.3)
    assert activated(auto) == {} and idle.asked == 1, "the next pass sees no turn end, and S is no shell yet"
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert activated(auto) == {"B": [{"order_window_front": False}]}, "the board is taken once the user is idle"
    assert logged[-1] == "w1: auto: focus to B, it waits, and S had no session, 600 s without input"


def test_a_turn_that_ends_after_exactly_the_shell_pause_takes_the_focus_from_a_shell(tmp_path, auto):
    with_shell(auto)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=Idle(fausti.SHELL_PAUSE_SECONDS))
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged[-1] == "w1: auto: focus to B, its turn ended while S had no session, 30 s without input"


def test_a_turn_that_ends_while_the_user_is_active_in_a_shell_takes_no_focus_then_but_does_once_they_pause(tmp_path,
                                                                                                          auto):
    with_shell(auto)
    idle, clock = Idle(1.4), Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=idle, clock=clock)
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}
    assert logged[-1] == ("w1: auto: no focus to B, its turn ended while S had no session but a key or click came "
                          "1 s before")
    idle.seconds = 9.0
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)  # S is a shell now: the board's wait is looked at
    assert activated(auto) == {} and idle.asked == 2
    idle.seconds = 40.0  # the next look comes 21 s after the last: 30 less the 9 s it read
    passes(the_watcher, clock, 21.0)
    assert activated(auto) == {"B": [{"order_window_front": False}]} and idle.asked == 3
    assert logged[-1] == "w1: auto: focus to B, it waits, and S had no session, 40 s without input"


def test_a_turn_that_ends_under_a_shell_takes_no_focus_when_the_idle_time_is_unknown(tmp_path, auto):
    class Unknown(Idle):
        def __call__(self):
            self.asked += 1

    with_shell(auto)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=Unknown())
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}
    assert logged[-1] == ("w1: auto: no focus to B, its turn ended while S had no session but the time since the "
                          "last key or click is unknown")


# ---- a user idle in a shell is taken to a board that waits ---------------------------------------------------------


@pytest.fixture
def waiting(tmp_path, auto):
    """The auto window with the shell S selected (A and C busy) and B idle since before the watcher starts, so no turn
    ends in the passes."""
    write_session(tmp_path, 12, "idle", 50)
    return with_shell(auto)


def resting_pass(tmp_path, window, idle, **kwargs):
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(window), idle=idle, clock=clock, **kwargs)
    run(the_watcher)
    return the_watcher, logged, clock


def test_resting_is_the_leftmost_board_waiting_or_idle_and_none_working_finished_or_without_session():
    boards = {"S": None, "F": board("finished", 1), "A": board("waiting", 9), "B": board("idle", 2),
              "C": board("busy", 3)}
    assert fausti_watch.resting(["S", "F", "A", "B", "C"], boards) == "A"
    assert fausti_watch.resting(["S", "F", "B", "A", "C"], boards) == "B"
    assert fausti_watch.resting(["S", "F", "C"], boards) is None
    assert fausti_watch.resting([], boards) is None


def test_a_user_idle_in_a_shell_is_taken_to_the_board_that_waits_with_no_turn_ending(tmp_path, waiting):
    idle = Idle(95.0)
    the_watcher, logged, clock = resting_pass(tmp_path, waiting, idle)
    assert activated(waiting) == {} and idle.asked == 0, "S has read no session for no time yet: nothing is read"
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert activated(waiting) == {"B": [{"order_window_front": False}]}
    assert idle.asked == 1
    assert logged == ["w1: B to the front: B A C S",  # A is busy and first: the close target goes ahead of it
                      "w1: auto: focus to B, it waits, and S had no session, 95 s without input"]
    waiting.current_tab = waiting.tabs[0]
    passes(the_watcher, clock, 1.3)
    assert activated(waiting) == {"B": [{"order_window_front": False}]} and idle.asked == 1, "a Claude tab is left alone"


def test_the_shell_takes_the_board_that_has_waited_longest_not_the_newest_turn_end(tmp_path, waiting):
    write_session(tmp_path, 11, "waiting", 20)
    the_watcher, logged, clock = resting_pass(tmp_path, waiting, Idle(60.0))
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert ids(waiting) == ["A", "B", "C", "S"] and list(activated(waiting)) == ["A"]


def test_a_user_who_is_active_in_a_shell_is_left_alone_and_the_idle_time_is_read_again_only_when_it_could_have_passed(
        tmp_path, waiting):
    idle = Idle(12.0)
    the_watcher, logged, clock = resting_pass(tmp_path, waiting, idle)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert idle.asked == 1 and activated(waiting) == {}
    assert all("no focus" not in line for line in logged), "nothing is logged: it is no turn end that was missed"
    for _ in range(10):  # the 18 s that remain of the 30
        passes(the_watcher, clock, 1.3)
    assert idle.asked == 1
    idle.seconds = 31.0
    passes(the_watcher, clock, 6.0)  # 19 s after the reading: past the 18 s it said were left
    assert idle.asked == 2 and list(activated(waiting)) == ["B"]


def test_a_key_pressed_meanwhile_only_postpones_the_next_look(tmp_path, waiting):
    idle = Idle(29.0)
    the_watcher, _, clock = resting_pass(tmp_path, waiting, idle)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    idle.seconds = 2.0  # a key came after that reading
    passes(the_watcher, clock, 1.3)
    assert idle.asked == 2 and activated(waiting) == {}, "the look is due 1 s after the first one"
    passes(the_watcher, clock, 28.0)
    assert idle.asked == 3 and activated(waiting) == {}
    passes(the_watcher, clock, 30.0)
    assert idle.asked == 4


def test_manual_takes_no_user_idle_in_a_shell_to_a_board_and_reads_no_idle_time(tmp_path, waiting):
    waiting.variables = {"user.faustiMode": "manual"}
    the_watcher, _, clock = resting_pass(tmp_path, waiting, Idle())  # reading the idle time fails the test
    passes(the_watcher, clock, 60.0)
    assert activated(waiting) == {}


def test_an_unknown_idle_time_takes_no_focus_and_is_asked_again_the_next_pass(tmp_path, waiting):
    class Unknown(Idle):
        def __call__(self):
            self.asked += 1

    idle = Unknown()
    the_watcher, _, clock = resting_pass(tmp_path, waiting, idle)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    passes(the_watcher, clock, 1.3)
    assert idle.asked == 2 and activated(waiting) == {}


def test_a_jump_to_a_board_that_waits_arms_the_raise_like_a_turn_end(tmp_path, waiting):
    the_watcher, _, clock = resting_pass(tmp_path, waiting, Idle(95.0), config=scoped(tmp_path, "app"))  # iTerm2 active
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert list(activated(waiting)) == ["B"]
    assert the_watcher.raising is not None and the_watcher.raising.tab_id == "B"


def test_a_shell_with_no_board_waiting_reads_no_idle_time(tmp_path, auto):
    with_shell(auto)  # A, B and C busy: Idle() fails the test when it is read
    the_watcher, _, clock = resting_pass(tmp_path, auto, Idle())
    passes(the_watcher, clock, 60.0)
    assert activated(auto) == {}


def test_a_finished_board_is_not_taken_to_a_user_idle_in_a_shell(tmp_path, project, waiting):
    write_list(project, "- [x] a")
    bind("s2", "a")
    write_session(tmp_path, 12, "idle", 50, sessionId="s2", cwd=str(project))  # B: idle, every task it holds closed
    the_watcher, _, clock = resting_pass(tmp_path, waiting, Idle())  # a read of the idle time fails the test
    passes(the_watcher, clock, 60.0)
    assert activated(waiting) == {}


def test_a_turn_that_ends_while_the_user_is_idle_in_a_shell_still_takes_the_tab_that_ended(tmp_path, waiting):
    """B waited before the user sat down; A's turn ends now: `jump` names A, the rule for a waiting board is no turn end."""
    write_session(tmp_path, 11, "busy", 11)
    idle, clock = Idle(99.0), Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(waiting), idle=idle, clock=clock)
    run(the_watcher)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert list(activated(waiting)) == ["B"], "the idle shell is taken to B, which waited"
    waiting.current_tab = waiting.tabs[-1]  # the user goes back to the shell; A's turn ends
    write_session(tmp_path, 11, "idle", 90)
    passes(the_watcher, clock, 1.3)
    assert list(activated(waiting)) == ["B", "A"]
    assert logged[-1] == "w1: auto: focus to A, its turn ended while S had no session, 99 s without input"


def test_manual_takes_no_focus_from_a_shell_and_reads_no_idle_time(tmp_path, auto):
    auto.variables = {"user.faustiMode": "manual"}
    with_shell(auto)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))  # Idle(): reading it fails the test
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}
    assert logged == ["w1: B to not-working: B A C S"]


@pytest.mark.parametrize("focused", ["idle", "waiting"])
def test_a_turn_that_ends_under_a_claude_tab_not_busy_takes_no_focus_and_reads_no_idle_time(tmp_path, auto, focused):
    write_session(tmp_path, 13, focused, 5)
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))  # Idle(): reading it fails the test
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}


@pytest.mark.parametrize("now", ["waiting", "idle"])
def test_manual_orders_the_tabs_like_auto_and_never_moves_the_focus(tmp_path, auto, now):
    auto.variables = {"user.faustiMode": "manual"}
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 12, now, 50)
    run(the_watcher)
    assert ids(auto) == ["B", "A", "C"]
    assert activated(auto) == {}
    assert logged == ["w1: B to not-working: B A C"]


@pytest.mark.parametrize("mode", ["manual", "auto"])
@pytest.mark.parametrize("before", ["idle", "waiting", "shell"])
def test_the_focused_tab_moves_once_the_user_sends_it_a_message(tmp_path, auto, before, mode):
    """A is focused and not working; the user's message makes it busy: it goes after C now and keeps the focus."""
    auto.variables = {"user.faustiMode": mode}
    write_session(tmp_path, 11, before, 5)
    auto.current_tab = auto.tabs[0]
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 11, "busy", 50)
    run(the_watcher)
    assert ids(auto) == ["B", "C", "A"]
    assert auto.current_tab.tab_id == "A"
    assert activated(auto) == {}, "every other tab works: no board to go to"
    assert logged == ["w1: A to working: B C A"]


@pytest.fixture
def played(tmp_path):
    """A window flagged auto: A waiting, B idle, C idle under the focus, D busy (pids 11 to 14)."""
    for pid, status in ((11, "waiting"), (12, "idle"), (13, "idle"), (14, "busy")):
        write_session(tmp_path, pid, status, pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13), tab("D", 14)], mode="auto")
    window.current_tab = window.tabs[2]
    return window


@pytest.mark.parametrize("before", ["idle", "waiting", "shell"])
def test_auto_selects_the_leftmost_board_once_the_user_sends_the_focused_tab_a_message(tmp_path, played, before):
    write_session(tmp_path, 13, before, 13)
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert ids(played) == ["A", "B", "D", "C"]
    assert activated(played) == {"A": [{"order_window_front": False}]}
    assert logged == ["w1: C to working: A B D C", "w1: auto: focus to A, the leftmost board, C started working"]
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}, "once per message"


def test_manual_never_selects_the_leftmost_board(tmp_path, played):
    played.variables = {"user.faustiMode": "manual"}
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert ids(played) == ["A", "B", "D", "C"]
    assert activated(played) == {}
    assert logged == ["w1: C to working: A B D C"]


# ---- a maximized pane: iTerm2 lists only it in `tab.sessions` (docs/fausti-tab-after-answer.md) -----------------------


def with_maximized_draft(window, tab_id="C"):
    """`tab_id` gets a second pane with no Claude on its tty (a draft, a `tn ask` form), maximized: the Claude pane is
    minimized. Returns the draft pane."""
    target = next(t for t in window.tabs if t.tab_id == tab_id)
    draft = FakeSession(f"{tab_id}.draft", "/dev/ttys098")
    target.sessions.append(draft)
    target.maximize(draft)
    return draft


def test_the_focused_tab_whose_claude_pane_is_hidden_by_a_maximized_one_still_has_its_board(tmp_path, played):
    with_maximized_draft(played)
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    assert the_watcher.seen["w1"]["C"] == board("idle", 13).rank, "read through all_sessions: not `None`, no shell"
    assert logged == [] and played.tabs[2].sessions[0].reads == 1 and played.tabs[2].minimized_sessions[0].reads == 1


def test_the_focus_jumps_when_the_session_starts_working_in_the_pass_its_hidden_pane_comes_back(tmp_path, played):
    """The incident of 2026-12-11: a draft closes, a notification wakes the session: no pass saw the pane back and the
    session not busy. The pane is hidden for the passes before; it returns with the status in one pass."""
    draft = with_maximized_draft(played)
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    run(the_watcher)
    played.tabs[2].sessions.remove(draft)  # the draft pane closes: iTerm2 restores the Claude pane
    played.tabs[2].restore()
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert ids(played) == ["A", "B", "D", "C"]
    assert activated(played) == {"A": [{"order_window_front": False}]}
    assert logged == ["w1: C to working: A B D C", "w1: auto: focus to A, the leftmost board, C started working"]


def test_the_focus_jumps_when_the_session_starts_working_behind_a_maximized_pane(tmp_path, played):
    with_maximized_draft(played)
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert ids(played) == ["A", "B", "D", "C"]
    assert logged == ["w1: C to working: A B D C", "w1: auto: focus to A, the leftmost board, C started working"]


def test_a_user_reading_a_maximized_pane_is_not_taken_away_for_being_idle(tmp_path, played):
    """With the Claude pane hidden the tab read as a shell, so 30 s of no key or click ended in `resting`: the idle
    time is not even read now (`Idle()` fails the test when it is)."""
    with_maximized_draft(played)
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(played), clock=clock)
    run(the_watcher)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    passes(the_watcher, clock, 40.0)
    assert activated(played) == {} and logged == []


def test_a_tab_whose_only_panes_hold_no_claude_is_still_a_shell_with_one_maximized(tmp_path, played):
    """The change reads the hidden panes too, so a tab with no Claude anywhere stays one that has no session."""
    shell = FakeTab("S", "/dev/ttys097", "/dev/ttys099")
    shell.maximize(shell.sessions[1])
    played.tabs.append(shell)
    the_watcher, _ = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    assert the_watcher.seen["w1"]["S"] is None


def test_a_reply_to_a_turn_that_ended_under_the_focus_selects_the_leftmost_board(tmp_path, auto):
    """C went idle under the focus, so plan still records it working: the user's reply moves nothing, yet C was
    played."""
    write_session(tmp_path, 11, "idle", 5)
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 13, "idle", 40)
    run(the_watcher)
    assert the_watcher.placed["w1"]["C"] == WORKING and activated(auto) == {}
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert auto.calls == []
    assert activated(auto) == {"A": [{"order_window_front": False}]}


def test_the_leftmost_board_beats_a_turn_that_ends_in_the_same_pass(tmp_path, auto):
    """A idle already, B's turn ends as the user plays C: B would be jump's, but A has waited longer."""
    write_session(tmp_path, 11, "idle", 5)
    write_session(tmp_path, 13, "idle", 7)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 40)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert jump({"A": rank("idle"), "B": rank("busy"), "C": rank("idle")},
                {"A": board("idle", 5), "B": board("idle", 40), "C": board("busy", 50)}, "C") == "B"
    assert activated(auto) == {"A": [{"order_window_front": False}]}
    assert logged[-1] == "w1: auto: focus to A, the leftmost board, C started working"


def close(window, tab_id, selected):
    """iTerm2 closing a tab: it leaves the bar and `selected` (a tab id, or None while the closed tab is still named
    selected) is the window's current tab."""
    window.tabs = [t for t in window.tabs if t.tab_id != tab_id]
    window.current_tab = next((t for t in window.tabs if t.tab_id == selected), None)


@pytest.mark.parametrize("selected", ["D", None])
def test_auto_selects_the_leftmost_board_once_the_focused_tab_closes(tmp_path, played, selected):
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", selected)
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}
    assert logged == ["w1: auto: focus to A, the leftmost board, C closed"]
    played.current_tab = played.tabs[0]
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}, "once per close"


def test_manual_selects_nothing_when_the_focused_tab_closes(tmp_path, played):
    played.variables = {"user.faustiMode": "manual"}
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    assert (activated(played), logged) == ({}, [])
    run(the_watcher)
    assert (activated(played), the_watcher.recheck) == ({}, {}), "no second look either"


def test_a_tab_that_closes_behind_the_focus_moves_no_focus(tmp_path, played):
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "A", "C")
    run(the_watcher)
    assert (activated(played), logged) == ({}, [])


def test_a_close_that_leaves_iterm2_on_the_leftmost_board_selects_nothing(tmp_path, played):
    played.current_tab = played.tabs[0]
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "A", "B")
    run(the_watcher)
    assert activated(played) == {}
    assert logged == ["w1: auto: A closed, the focus is on B, the leftmost board"]


def test_a_close_with_every_other_tab_busy_selects_the_first_tab(tmp_path, auto):
    """C, the rightmost, closed: iTerm2 left the focus on B, the new last tab, and made no late pick."""
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    close(auto, "C", "B")
    run(the_watcher)
    assert activated(auto) == {"A": [AGAIN]}
    assert logged == ["w1: auto: focus to A, the first tab, no board left, C closed"]
    run(the_watcher)  # the fake's select changes no `current_tab`: the focus still reads B
    assert activated(auto) == {"A": [AGAIN, AGAIN]}
    assert logged[-1] == "w1: auto: focus to A, the first tab, no board left again, iTerm2 picked B after a close"
    run(the_watcher)
    assert activated(auto) == {"A": [AGAIN, AGAIN]}, "one second look per close"


def test_a_close_with_every_other_tab_busy_that_leaves_iterm2_on_the_first_tab_selects_nothing(tmp_path, auto):
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    close(auto, "C", "A")
    run(the_watcher)
    run(the_watcher)
    assert activated(auto) == {}
    assert logged == ["w1: auto: C closed, the focus is on A, the first tab, no board left"], "the close is logged once"


@pytest.mark.parametrize("late", [None, "A", "B"])
def test_a_close_seen_first_as_a_new_selection_is_a_close_all_the_same(tmp_path, played, late):
    """iTerm2 sends the new selection before the layout that drops the closed tab (357 ms apart, 165 ms with the old
    list still read, seen live): a pass between the two reads D as the focus and C still in the bar, and the next pass
    finds D, the last focus it recorded, open. With the late pick not landed (None), or landed on B (any tab but
    the leftmost board), the close still selects the leftmost board; on A it selects nothing and says so."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    pick(played, "D")  # iTerm2's first pick, C still in the bar
    run(the_watcher)
    assert (activated(played), logged) == ({}, [])
    close(played, "C", late or "D")
    run(the_watcher)
    if late == "A":
        assert (activated(played), logged) == ({}, ["w1: auto: C closed, the focus is on A, the leftmost board"])
    else:
        assert activated(played) == {"A": [AGAIN]}
        assert logged == ["w1: auto: focus to A, the leftmost board, C closed"]
    assert the_watcher.recheck["w1"].target == "A", "the 3.5 s of looks for iTerm2's late pick is armed too"


def test_a_focus_that_moved_off_a_tab_that_stays_open_selects_nothing(tmp_path, played):
    """The user's own switch from C to D: C is still in the bar, and a close of C two passes later is behind the
    focus."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    pick(played, "D")
    run(the_watcher)
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    assert (activated(played), logged) == ({}, [])


def test_the_cost_a_tab_closing_right_after_a_hand_switch_off_it_is_a_close_of_the_focus(tmp_path, played):
    """What `departed` cannot tell apart: the user switches from C to D and C closes before the next pass (as its
    session ends, or its x is clicked), so the pass reads the iTerm2 race above. The focus goes to the board; the rule
    "a tab that closes behind the focus moves nothing" holds from the second pass after the switch on (the test before)."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    pick(played, "D")
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN]}
    assert logged == ["w1: auto: focus to A, the leftmost board, C closed"]


def test_manual_ignores_a_close_seen_first_as_a_new_selection(tmp_path, played):
    played.variables = {"user.faustiMode": "manual"}
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    pick(played, "D")
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    assert (activated(played), logged, the_watcher.departed, the_watcher.recheck) == ({}, [], {}, {})


def test_done_closing_the_tab_the_focus_already_left_selects_nothing_more(tmp_path, played):
    """/done: the user's message makes C busy, `head` selects A, and C's session closes its tab seconds later."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}
    close(played, "C", "A")
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}
    assert logged == ["w1: C to working: A B D C", "w1: auto: focus to A, the leftmost board, C started working"]


AGAIN = {"order_window_front": False}


@pytest.mark.parametrize("hop", ["B", "D"])
def test_the_pass_after_a_close_selects_the_leftmost_board_again_once_iterm2_picked_another(tmp_path, played, hop):
    """iTerm2 selects twice after a close: the watcher's select of A landed between the two, and its late pick won.
    The fake's select changes no `current_tab`, so the late pick is the hop set here."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    played.current_tab = next(t for t in played.tabs if t.tab_id == hop)
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN, AGAIN]}
    assert logged == ["w1: auto: focus to A, the leftmost board, C closed",
                      f"w1: auto: focus to A, the leftmost board again, iTerm2 picked {hop} after a close"]
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN, AGAIN]}, "one second look per close"


def test_the_pass_after_a_close_selects_the_board_iterm2_first_picked_once_it_left_it(tmp_path, played):
    """iTerm2's first pick, A, was the leftmost board, so the close selected nothing; its late pick went to D."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "A")
    run(the_watcher)
    assert (activated(played), logged) == ({}, ["w1: auto: C closed, the focus is on A, the leftmost board"])
    played.current_tab = played.tabs[2]  # D
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN]}
    assert logged[1:] == ["w1: auto: focus to A, the leftmost board again, iTerm2 picked D after a close"]


def test_a_hand_pick_two_passes_after_a_close_is_left_alone(tmp_path, played):
    the_watcher, _ = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    played.current_tab = played.tabs[0]  # A: the select held
    run(the_watcher)
    played.current_tab = played.tabs[1]  # B, the user's pick
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN]}


def raced_window(tmp_path):
    """A flagged window with a busy first tab: A busy (seen first, so not moved), B idle (the leftmost board), C idle
    and D busy under the focus (pids 11 to 14)."""
    for pid, status in ((11, "busy"), (12, "idle"), (13, "idle"), (14, "busy")):
        write_session(tmp_path, pid, status, pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13), tab("D", 14)], mode="auto")
    window.current_tab = window.tabs[3]
    return window


@pytest.fixture
def raced(tmp_path, monkeypatch):
    """`raced_window` with the bar kept as it stands (`close_first` does nothing), the bar the looks of `closed_again`
    are for: iTerm2's late pick after a close goes to A, the first tab, not to the board."""
    monkeypatch.setattr(fausti_watch, "close_first", lambda order, boards, focused, now_ms=0: (order, None))
    return raced_window(tmp_path)


def passes(the_watcher, clock, seconds):
    """A pass `seconds` after the last one."""
    clock.seconds += seconds
    run(the_watcher)


def pick(window, tab_id):
    window.current_tab = next(t for t in window.tabs if t.tab_id == tab_id)


def test_a_late_pick_after_the_second_look_is_selected_over_by_the_third(tmp_path, raced):
    """The miss of ADR-046: the pass that saw the close came 0.3 s after it, its look 1 s later found the board held,
    and iTerm2's late pick, 1.66 s after the close, landed then."""
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(raced), clock=clock)
    run(the_watcher)
    close(raced, "D", "C")  # iTerm2's first pick: C, the left neighbour
    passes(the_watcher, clock, 0.3)
    assert activated(raced) == {"B": [AGAIN]}
    pick(raced, "B")  # the select held
    passes(the_watcher, clock, 1.0)
    assert activated(raced) == {"B": [AGAIN]}, "held: nothing to do, and the looks go on"
    pick(raced, "A")  # the late pick: the bar's first tab, 1.66 s after the close
    passes(the_watcher, clock, 1.0)
    assert activated(raced) == {"B": [AGAIN, AGAIN]}
    assert logged == ["w1: auto: focus to B, the leftmost board, D closed",
                      "w1: auto: focus to B, the leftmost board again, iTerm2 picked A after a close"]


def test_the_looks_after_a_close_end_after_recheck_ms(tmp_path, raced):
    clock = Clock(100.0)
    the_watcher, _ = watcher(tmp_path, FakeApp(raced), clock=clock)
    run(the_watcher)
    close(raced, "D", "B")
    passes(the_watcher, clock, 0.3)
    assert activated(raced) == {}
    pick(raced, "A")
    passes(the_watcher, clock, RECHECK_MS / 1000 - 0.1)
    assert activated(raced) == {"B": [AGAIN]}, "still looking"
    pick(raced, "A")
    passes(the_watcher, clock, 0.2)
    assert activated(raced) == {"B": [AGAIN]}, "the window ended"
    assert the_watcher.recheck == {}


def test_a_hand_pick_after_the_first_look_is_left_alone_but_the_late_pick_is_not(tmp_path, raced):
    clock = Clock(100.0)
    the_watcher, _ = watcher(tmp_path, FakeApp(raced), clock=clock)
    run(the_watcher)
    close(raced, "D", "B")
    passes(the_watcher, clock, 0.3)
    passes(the_watcher, clock, 1.0)  # the first look
    pick(raced, "C")  # the user's
    passes(the_watcher, clock, 1.0)
    assert activated(raced) == {}, "not the bar's first tab"
    pick(raced, "A")  # a late pick still to come
    passes(the_watcher, clock, 1.0)
    assert activated(raced) == {"B": [AGAIN]}


def test_a_look_ends_when_its_target_is_no_longer_the_close_target(tmp_path, raced):
    clock = Clock(100.0)
    the_watcher, _ = watcher(tmp_path, FakeApp(raced), clock=clock)
    run(the_watcher)
    close(raced, "D", "B")
    passes(the_watcher, clock, 0.3)
    assert the_watcher.recheck["w1"].target == "B"
    write_session(tmp_path, 11, "idle", 5000)  # A, the busy first tab, is a board now and the leftmost
    passes(the_watcher, clock, 1.0)
    assert the_watcher.recheck == {}
    pick(raced, "C")
    passes(the_watcher, clock, 1.0)
    assert activated(raced) == {}


# ---- the close target first (ADR-046): iTerm2's late pick is the bar's first tab ---------------------------------


CLOSE_BOARDS = {"A": board("busy", 1), "B": board("idle", 2), "C": board("idle", 3), "D": board("busy", 4)}


def test_close_first_puts_the_leftmost_board_of_the_other_tabs_first():
    assert fausti_watch.close_first(["A", "B", "C", "D"], CLOSE_BOARDS, "D") == (["B", "A", "C", "D"], "B")
    assert fausti_watch.close_first(["A", "B", "C", "D"], CLOSE_BOARDS, None) == (["B", "A", "C", "D"], "B")


def test_close_first_moves_nothing_when_the_leftmost_board_is_first_or_none_is_left():
    assert fausti_watch.close_first(["B", "C", "A", "D"], CLOSE_BOARDS, "D") == (["B", "C", "A", "D"], None)
    busy = {tab_id: board("busy", n) for n, tab_id in enumerate("ABC")}
    assert fausti_watch.close_first(["A", "B", "C"], busy, "C") == (["A", "B", "C"], None), "the first tab"
    assert fausti_watch.close_first(["A"], busy, "A") == (["A"], None)
    assert fausti_watch.close_first([], {}, None) == ([], None)


def test_close_first_goes_right_after_the_focused_tab_when_that_is_the_first_tab():
    """The focused tab closing leaves the bar from the next tab on: the target is the first tab then."""
    assert fausti_watch.close_first(["D", "A", "B", "C"], CLOSE_BOARDS, "D") == (["D", "B", "A", "C"], "B")
    assert fausti_watch.close_first(["D", "B", "A", "C"], CLOSE_BOARDS, "D") == (["D", "B", "A", "C"], None)
    assert fausti_watch.close_first(["B", "A", "C", "D"], CLOSE_BOARDS, "B") == (["B", "C", "A", "D"], "C")


def test_close_first_leaves_a_finished_board_in_its_grace_where_it_stands():
    """A `/done` session is closing: it is no close target, but the board `plan` put first is not moved past."""
    boards = {"F": board("finished", 100_000), "A": board("busy", 1), "B": board("idle", 2)}
    assert fausti_watch.close_first(["F", "A", "B"], boards, "B", 100_000) == (["F", "A", "B"], None)
    assert fausti_watch.close_first(["F", "A", "B"], boards, "B", 100_000 + FINISHED_GRACE_MS) == (["F", "A", "B"], None)
    assert fausti_watch.close_first(["A", "F", "B"], boards, "B", 100_000) == (["A", "F", "B"], None), "no board but F"


def test_a_pass_puts_the_close_target_first_and_logs_it(tmp_path):
    window = raced_window(tmp_path)  # A busy first (seen first, not moved), B the leftmost board
    the_watcher, logged = watcher(tmp_path, FakeApp(window))
    run(the_watcher)
    assert ids(window) == ["B", "A", "C", "D"]
    assert logged == ["w1: B to the front: B A C D"]
    run(the_watcher)
    assert ids(window) == ["B", "A", "C", "D"] and len(logged) == 1, "in place: nothing more"


def test_manual_keeps_the_bar_as_it_stands(tmp_path):
    window = raced_window(tmp_path)
    window.variables = {"user.faustiMode": "manual"}
    the_watcher, logged = watcher(tmp_path, FakeApp(window))
    run(the_watcher)
    assert ids(window) == ["A", "B", "C", "D"] and logged == []


def test_the_target_goes_right_after_the_focused_tab_when_that_is_first(tmp_path):
    window = raced_window(tmp_path)
    window.tabs = [window.tabs[0], window.tabs[3], window.tabs[1], window.tabs[2]]  # A D B C
    window.current_tab = window.tabs[0]  # A
    the_watcher, logged = watcher(tmp_path, FakeApp(window))
    run(the_watcher)
    assert ids(window) == ["A", "B", "D", "C"] and logged == ["w1: B to the front: A B D C"]


def test_a_close_is_selected_once_when_iterm2s_late_pick_is_the_first_tab_it_made_first(tmp_path):
    """With B first, the late pick of iTerm2 after the close lands where the watcher selected: nothing jumps twice."""
    window = raced_window(tmp_path)
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(window), clock=clock)
    run(the_watcher)
    close(window, "D", "C")  # iTerm2's first pick: C, the left neighbour
    passes(the_watcher, clock, 0.3)
    assert activated(window) == {"B": [AGAIN]}
    assert ids(window) == ["B", "C", "A"], "the board that follows the target is first once the target closes"
    pick(window, "B")  # iTerm2's late pick: the bar's first tab
    passes(the_watcher, clock, 1.0)
    passes(the_watcher, clock, 1.0)
    assert activated(window) == {"B": [AGAIN]}
    assert logged == ["w1: B to the front: B A C D", "w1: C to the front: B C A",
                      "w1: auto: focus to B, the leftmost board, D closed"]


def test_no_second_look_when_the_board_starts_working_meanwhile(tmp_path, played):
    the_watcher, _ = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "D")
    run(the_watcher)
    write_session(tmp_path, 11, "busy", 60)
    run(the_watcher)
    assert ids(played) == ["B", "D", "A"]
    assert activated(played) == {"A": [AGAIN]}


def test_a_play_in_the_pass_after_a_close_wins_over_the_second_look(tmp_path, played):
    """iTerm2 left the focus on B, the user wrote to it before the watcher's select of A showed: `head`'s."""
    the_watcher, logged = watcher(tmp_path, FakeApp(played))
    run(the_watcher)
    close(played, "C", "B")
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 60)
    run(the_watcher)
    assert activated(played) == {"A": [AGAIN, AGAIN]}
    assert logged[-1] == "w1: auto: focus to A, the leftmost board, B started working"


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_the_focused_tab_that_stops_working_waits_until_the_focus_leaves(tmp_path, auto, mode):
    auto.variables = {"user.faustiMode": mode}
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 13, "idle", 50)
    run(the_watcher)
    assert (auto.calls, logged) == ([], [])
    auto.current_tab = auto.tabs[0]
    run(the_watcher)
    assert ids(auto) == ["C", "A", "B"]
    assert activated(auto) == {}


def test_no_focus_while_the_user_reads_an_answer_in_the_focused_tab(tmp_path, auto):
    """C went idle under the focus (plan's record still calls it working): the focused tab is not busy."""
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 13, "idle", 40)
    run(the_watcher)
    assert the_watcher.placed["w1"]["C"] == WORKING
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}


def test_a_turn_that_ends_in_a_shell_takes_the_focus(tmp_path, auto):
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 11, "shell", 50)
    run(the_watcher)
    assert activated(auto) == {"A": [{"order_window_front": False}]}


def test_nothing_jumps_on_the_first_pass(tmp_path, auto):
    write_session(tmp_path, 12, "idle", 50)
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    assert activated(auto) == {}


def test_a_tab_that_went_idle_under_the_focus_does_not_call_it_back(tmp_path, auto):
    auto.current_tab = auto.tabs[0]
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 11, "idle", 50)
    run(the_watcher)
    auto.current_tab = auto.tabs[2]
    run(the_watcher)
    assert the_watcher.placed["w1"]["A"] == NOT_WORKING, "plan sees A's turn end only now, once the focus left it"
    assert activated(auto) == {}


def test_a_session_that_starts_in_a_tab_behind_takes_no_focus(tmp_path, auto):
    (tmp_path / "12.json").unlink()
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}


def test_a_failed_select_is_logged_and_the_order_kept(tmp_path, auto):
    the_watcher, logged = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    b = auto.tabs[1]
    b.fail = RuntimeError("tab closed")
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert ids(auto) == ["B", "A", "C"] and the_watcher.placed["w1"]["B"] == NOT_WORKING
    assert logged[-1].startswith("w1: no focus to B:") and "tab closed" in logged[-1]
    b.fail = None
    run(the_watcher)
    assert activated(auto) == {}, "not tried again: the turn ended a pass ago"


def test_a_failed_move_tries_the_jump_again_with_it(tmp_path, auto):
    the_watcher, _ = watcher(tmp_path, FakeApp(auto))
    run(the_watcher)
    auto.fail = RuntimeError("tab closed")
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {}
    auto.fail = None
    run(the_watcher)
    assert ids(auto) == ["B", "A", "C"]
    assert activated(auto) == {"B": [{"order_window_front": False}]}


def test_a_window_unflagged_or_closed_forgets_what_it_saw(tmp_path, auto, three):
    three.window_id = "w2"
    app = FakeApp(auto, three)
    the_watcher, _ = watcher(tmp_path, app)
    run(the_watcher)
    assert set(the_watcher.seen) == set(the_watcher.focus) == {"w1", "w2"}
    the_watcher.recheck = {"w1": Recheck("A", 1e18), "w2": Recheck("B", 1e18)}  # as a close would leave them
    auto.variables = {"user.faustiMode": "off"}
    run(the_watcher)
    assert set(the_watcher.seen) == set(the_watcher.focus) == {"w2"}
    assert "w1" not in the_watcher.recheck
    the_watcher.recheck["w2"] = Recheck("B", 1e18)
    the_watcher.rest_after["w2"] = 1e18
    app.terminal_windows = []
    run(the_watcher)
    assert the_watcher.seen == the_watcher.focus == the_watcher.recheck == the_watcher.rest_after == {}


# ---- the scope: a turn-end jump may also bring the window to the front, once the user pauses -------------------------


@pytest.mark.parametrize(("scope", "active", "key", "raised"), [
    ("window", False, "w9", False),
    ("window", True, "w9", False),
    ("app", True, "w9", True),
    ("app", False, "w9", False),
    ("app", None, "w9", False),
    ("app", True, "w1", False),
    ("desktop", False, "w9", True),
    ("desktop", False, "w1", True),
    ("desktop", None, None, True),
    ("desktop", True, "w9", True),
    ("desktop", True, "w1", False),
])
def test_reach(scope, active, key, raised):
    assert reach(scope, active, key, "w1") is raised


def scoped(tmp_path, scope):
    path = tmp_path / "config" / "fausti.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"scope": scope}))
    return path


def turn_ends(tmp_path, window, app, scope, idle):
    """Pass 1 sees B busy; B goes idle and pass 2 jumps to it; iTerm2 then shows B selected, as its notification would.
    Returns (watcher, log) after pass 2."""
    if scope is not None:
        scoped(tmp_path, scope)
    the_watcher, logged = watcher(tmp_path, app, idle=idle)
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(window) == {"B": [{"order_window_front": False}]}
    window.current_tab = window.tabs[0]  # B, moved to the left end
    assert window.current_tab.tab_id == "B"
    return the_watcher, logged


ARMED = "w1: app: raise for B once no key or click came for 3 s"


def test_window_scope_raises_nothing_and_never_reads_the_idle_time(tmp_path, auto):
    app = FakeApp(auto)
    the_watcher, logged = turn_ends(tmp_path, auto, app, None, Idle())
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0 and app.activations == []
    assert logged == ["w1: B to not-working: B A C", "w1: auto: focus to B, its turn ended while C was busy"]


def test_app_scope_raises_the_window_the_pass_after_the_jump_once_the_user_paused(tmp_path, auto):
    app, idle = FakeApp(auto), Idle(5.0)
    the_watcher, logged = turn_ends(tmp_path, auto, app, "app", idle)
    assert logged[-1] == ARMED
    assert idle.asked == 0 and auto.raises == 0, "armed this pass: iTerm2 has not shown its select yet"
    run(the_watcher)
    assert auto.raises == 1 and app.activations == [], "app: the window only, iTerm2 is in front already"
    assert logged[-1] == "w1: app: raised for B, 5 s without input"
    assert the_watcher.raising is None
    run(the_watcher)
    assert auto.raises == 1, "once"


def test_a_turn_end_selected_from_a_shell_arms_the_raise_like_any_turn_end(tmp_path, auto):
    scoped(tmp_path, "app")
    with_shell(auto)
    idle = Idle(45.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), idle=idle)
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged[-1] == ARMED
    auto.current_tab = auto.tabs[0]  # B, as iTerm2's select notification would show it
    run(the_watcher)
    assert auto.raises == 1 and idle.asked == 2
    assert logged[-1] == "w1: app: raised for B, 45 s without input"


def test_the_raise_waits_while_the_user_types_and_goes_once_they_pause(tmp_path, auto):
    idle = Idle(0.4)
    the_watcher, logged = turn_ends(tmp_path, auto, FakeApp(auto), "app", idle)
    run(the_watcher)
    run(the_watcher)
    assert auto.raises == 0 and idle.asked == 2 and the_watcher.raising is not None
    idle.seconds = 3.0
    run(the_watcher)
    assert auto.raises == 1 and logged[-1] == "w1: app: raised for B, 3 s without input"


def test_desktop_brings_the_window_and_iterm2_over_another_app(tmp_path, auto):
    app = FakeApp(auto, active=False)
    the_watcher, logged = turn_ends(tmp_path, auto, app, "Desktop", Idle(9.0))
    assert logged[-1] == "w1: desktop: raise for B once no key or click came for 3 s"
    run(the_watcher)
    assert auto.raises == 1
    assert app.activations == [{"raise_all_windows": False, "ignoring_other_apps": True}]


def test_app_scope_never_takes_the_focus_from_another_app(tmp_path, auto):
    app = FakeApp(auto, active=False)
    the_watcher, logged = turn_ends(tmp_path, auto, app, "app", Idle())
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0
    assert logged[-1] == "w1: auto: focus to B, its turn ended while C was busy"


@pytest.mark.parametrize("scope", ["app", "desktop"])
def test_a_window_already_in_front_is_not_raised(tmp_path, auto, scope):
    app = FakeApp(auto, key="w1")
    the_watcher, _ = turn_ends(tmp_path, auto, app, scope, Idle())
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0 and app.activations == []


def test_a_scope_not_built_reads_as_window_and_is_logged(tmp_path, auto):
    the_watcher, logged = turn_ends(tmp_path, auto, FakeApp(auto), "universe", Idle())
    assert the_watcher.raising is None
    assert logged[-1] == (f"FaustiMode: {tmp_path / 'config' / 'fausti.json'}: scope 'universe' is not built yet; "
                          "read as window")


def pick_a(window, app):
    window.current_tab = window.tabs[1]


def b_works(window, app, tmp_path):
    write_session(tmp_path, 12, "busy", 60)


def b_session_ends(window, app, tmp_path):
    (tmp_path / "12.json").unlink()


def other_window(window, app):
    app.current_terminal_window_id = "w8"


def other_app(window, app):
    app.app_active = False


def unflagged(window, app):
    window.variables = {"user.faustiMode": "manual"}


def b_closed(window, app):
    window.tabs = [t for t in window.tabs if t.tab_id != "B"]
    window.current_tab = window.tabs[0]


@pytest.mark.parametrize(("move", "why"), [
    (pick_a, "another tab was picked"),
    (b_closed, "another tab was picked"),
    (b_works, "the tab is working or has no session"),
    (b_session_ends, "the tab is working or has no session"),
    (other_window, "the user moved to another window or app"),
    (other_app, "the user moved to another window or app"),
    (unflagged, "the window is no longer auto"),
])
def test_the_raise_is_dropped_when_the_user_moved_before_pausing(tmp_path, auto, move, why):
    app, idle = FakeApp(auto), Idle(0.5)
    the_watcher, logged = turn_ends(tmp_path, auto, app, "app", idle)
    run(the_watcher)
    assert the_watcher.raising is not None, "still typing"
    idle.seconds = 10.0
    args = (auto, app, tmp_path) if move in (b_works, b_session_ends) else (auto, app)
    move(*args)
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0 and idle.asked == 1
    assert f"w1: app: no raise for B, {why}" in logged


def test_desktop_coming_back_to_iterm2_by_hand_drops_the_raise(tmp_path, auto):
    app = FakeApp(auto, active=False)
    the_watcher, logged = turn_ends(tmp_path, auto, app, "desktop", Idle(9.0))
    app.app_active, app.current_terminal_window_id = True, "w8"
    run(the_watcher)
    assert auto.raises == 0 and app.activations == []
    assert logged[-1] == "w1: desktop: no raise for B, the user moved to another window or app"


def test_an_unknown_idle_time_drops_the_raise(tmp_path, auto):
    class Unknown(Idle):
        def __call__(self):
            self.asked += 1

    the_watcher, logged = turn_ends(tmp_path, auto, FakeApp(auto), "app", Unknown())
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0
    assert logged[-1] == "w1: app: no raise for B, the time since the last key or click is unknown"


def test_a_failed_raise_is_logged_and_not_tried_again(tmp_path, auto):
    the_watcher, logged = turn_ends(tmp_path, auto, FakeApp(auto), "app", Idle(5.0))
    auto.raise_fail = RuntimeError("window closed")
    run(the_watcher)
    assert the_watcher.raising is None
    assert logged[-1].startswith("w1: no raise for B:") and "window closed" in logged[-1]


def test_the_latest_jump_replaces_a_raise_still_waiting(tmp_path, auto, three):
    three.window_id = "w2"
    app = FakeApp(auto, three)
    the_watcher, _ = watcher(tmp_path, app, config=scoped(tmp_path, "app"))
    the_watcher.arm(auto, "B")
    assert the_watcher.raising == fausti_watch.Raise("w1", "B", "app", (True, "w9"))
    the_watcher.arm(three, "A")
    assert the_watcher.raising == fausti_watch.Raise("w2", "A", "app", (True, "w9"))
    app.current_terminal_window_id = "w1"
    the_watcher.arm(auto, "C")
    assert the_watcher.raising is None, "a jump in the window in front needs no raise, and the older one goes"


def test_a_play_raises_nothing_even_on_desktop(tmp_path, played):
    """The user sent the focused tab a message, so the window is in front: the leftmost board's select raises
    nothing."""
    app = FakeApp(played, active=False)
    the_watcher, _ = watcher(tmp_path, app, config=scoped(tmp_path, "desktop"))
    run(the_watcher)
    write_session(tmp_path, 13, "busy", 50)
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}
    run(the_watcher)
    assert the_watcher.raising is None and played.raises == 0 and app.activations == []


def test_a_close_raises_nothing_even_on_desktop(tmp_path, played):
    app = FakeApp(played, active=False)
    the_watcher, _ = watcher(tmp_path, app, config=scoped(tmp_path, "desktop"))
    run(the_watcher)
    played.tabs = [t for t in played.tabs if t.tab_id != "C"]
    played.current_tab = played.tabs[2]  # D, busy: iTerm2's pick, and its late pick too
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}]}
    run(the_watcher)
    assert activated(played) == {"A": [{"order_window_front": False}] * 2}, "the second look"
    assert the_watcher.raising is None and played.raises == 0 and app.activations == []


def test_manual_raises_nothing_even_on_desktop(tmp_path, auto):
    auto.variables = {"user.faustiMode": "manual"}
    app = FakeApp(auto, active=False)
    the_watcher, _ = watcher(tmp_path, app, config=scoped(tmp_path, "desktop"))
    run(the_watcher)
    write_session(tmp_path, 12, "idle", 50)
    run(the_watcher)
    run(the_watcher)
    assert the_watcher.raising is None and auto.raises == 0 and app.activations == []


def test_a_window_flagged_again_is_seen_anew_and_not_sorted(tmp_path, three):
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    three.variables = {"user.faustiMode": "off"}
    write_session(tmp_path, 12, "busy", 50)
    run(the_watcher)
    three.variables = {"user.faustiMode": "manual"}
    run(the_watcher)
    assert three.calls == []


def test_a_dead_pid_leaves_its_tab_without_a_queue(tmp_path, three):
    ps = {pid: row for pid, row in PS.items() if pid != 13}
    the_watcher, _ = watcher(tmp_path, FakeApp(three), ps=ps)
    run(the_watcher)
    write_session(tmp_path, 13, "waiting", 50)
    run(the_watcher)
    assert three.calls == []
    assert the_watcher.placed["w1"]["C"] is None


def test_a_stopped_claude_leaves_its_tab_without_a_queue(tmp_path, three):
    ps = {**PS, 13: Process("ttys013", "T", STARTED)}
    the_watcher, _ = watcher(tmp_path, FakeApp(three), ps=ps)
    run(the_watcher)
    write_session(tmp_path, 13, "waiting", 50)
    run(the_watcher)
    assert three.calls == []
    assert the_watcher.placed["w1"]["C"] is None


def test_a_session_whose_status_is_shell_is_not_working(tmp_path, three):
    write_session(tmp_path, 11, "busy", 11)
    three.tabs = [three.tabs[1], three.tabs[0], three.tabs[2]]
    the_watcher, logged = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    write_session(tmp_path, 13, "shell", 50)
    run(the_watcher)
    assert ids(three) == ["B", "C", "A"]
    assert logged == ["w1: C to not-working: B C A"]


# ---- the shells' zone, in the passes ----------------------------------------------------------------------------


@pytest.fixture
def shell_first(tmp_path):
    """A flagged window with a shell first: S (pid 14, no session file), A idle, B busy (pids 11, 12)."""
    write_session(tmp_path, 11, "idle", 11)
    write_session(tmp_path, 12, "busy", 12)
    return FakeWindow("w1", [tab("S", 14), tab("A", 11), tab("B", 12)])


def test_a_shell_left_of_the_claude_tabs_goes_right_once_it_has_read_no_session_for_the_grace(tmp_path, shell_first):
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(shell_first), clock=clock)
    run(the_watcher)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000 - 0.5)
    assert shell_first.calls == []
    passes(the_watcher, clock, 0.5)
    assert shell_first.calls == [["A", "B", "S"]]
    assert logged == ["w1: S to no-session: A B S"]
    passes(the_watcher, clock, 1.0)
    assert shell_first.calls == [["A", "B", "S"]]  # settled


def test_a_session_that_reads_no_session_for_one_pass_is_no_shell_and_moves_nothing(tmp_path):
    for pid, status in ((11, "idle"), (12, "idle"), (13, "busy")):
        write_session(tmp_path, pid, status, pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13)])
    clock = Clock(100.0)
    the_watcher, _ = watcher(tmp_path, FakeApp(window), clock=clock)
    run(the_watcher)
    (tmp_path / "11.json").rename(tmp_path / "11.json.part")  # the file half written, say
    passes(the_watcher, clock, 1.3)
    (tmp_path / "11.json.part").rename(tmp_path / "11.json")
    passes(the_watcher, clock, 1.3)
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert window.calls == []


def test_a_session_that_ended_leaves_its_tab_among_the_claude_ones_for_the_shells_after_the_grace(tmp_path):
    for pid, status in ((11, "idle"), (12, "idle"), (13, "busy")):
        write_session(tmp_path, pid, status, pid)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("C", 13)])
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(window), clock=clock)
    run(the_watcher)
    (tmp_path / "12.json").unlink()  # B's claude exited: a shell prompt is left in the tab
    passes(the_watcher, clock, 1.3)
    assert window.calls == []
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert window.calls == [["A", "C", "B"]]
    assert logged == ["w1: B to no-session: A C B"]


def test_a_tab_opened_right_of_the_shells_joins_its_block_when_its_claude_starts(tmp_path):
    write_session(tmp_path, 11, "idle", 11)
    write_session(tmp_path, 12, "busy", 12)
    window = FakeWindow("w1", [tab("A", 11), tab("B", 12), tab("S", 14)])
    clock = Clock(100.0)
    the_watcher, logged = watcher(tmp_path, FakeApp(window), clock=clock)
    run(the_watcher)
    window.tabs.append(tab("N", 13))  # iTerm2 opens it at the bar's end
    passes(the_watcher, clock, 1.3)
    assert window.calls == []
    write_session(tmp_path, 13, "idle", 130)  # its claude is up
    passes(the_watcher, clock, 1.3)
    assert ids(window) == ["A", "N", "B", "S"]
    assert logged == ["w1: N to not-working: A N B S"]


def test_a_shell_in_the_first_tab_of_a_window_just_flagged_is_repaired_at_the_grace(tmp_path, shell_first):
    shell_first.variables = {}
    the_watcher, _ = watcher(tmp_path, FakeApp(shell_first), clock=(clock := Clock(100.0)))
    run(the_watcher)
    shell_first.variables = {"user.faustiMode": "manual"}
    run(the_watcher)  # seen anew
    assert shell_first.calls == []
    passes(the_watcher, clock, SHELL_GRACE_MS / 1000)
    assert shell_first.calls == [["A", "B", "S"]]


# ---- the finished queue -----------------------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project folder for a TODO.md, with s.todo's state (the bindings) kept in tmp_path."""
    monkeypatch.setattr(todo, "STATE_DIR", tmp_path / "state")
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


def write_list(folder, *lines, bump=0):
    path = folder / "TODO.md"
    path.write_text("# Current\n" + "".join(f"{line}\n" for line in lines), encoding="utf-8")
    if bump:  # a rewrite within the same tick of the clock would keep the mtime the cache is keyed on
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + bump))


def bind(session_id, *texts):
    path = todo.task_file(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(todo.format_binding(list(texts), True), encoding="utf-8")


def tasks(*lines):
    return todo.parse(list(lines), live=False)


def test_a_session_whose_tasks_are_all_closed_holds_only_closed():
    listed = tasks("# Current", "- [x] a", "- [f] b", "- [m] c", "- [w] d", "- [ ] e")
    assert holds_only_closed(["a", "b", "c", "d"], listed)


@pytest.mark.parametrize("status", [" ", "-", "b"])
def test_one_task_still_open_is_not_finished(status):
    assert not holds_only_closed(["a", "b"], tasks("# Current", "- [x] a", f"- [{status}] b"))


def test_a_session_that_holds_no_task_is_not_finished():
    assert not holds_only_closed([], tasks("# Current", "- [x] a"))


def test_a_task_missing_from_the_list_is_not_finished():
    assert not holds_only_closed(["a", "reworded"], tasks("# Current", "- [x] a"))


def test_a_closed_copy_next_to_an_open_one_is_not_finished():
    assert not holds_only_closed(["a"], tasks("# Current", "- [ ] a", "# 2026-12-01", "- [x] a"))


def idle(session_id: str | None = "s1", cwd=None, status="idle", since=0):
    return Session(board(fausti_watch.STATUS_QUEUE[status], since), status, session_id, cwd and str(cwd), STARTED)


def test_an_idle_session_whose_tasks_are_closed_is_finished(tmp_path, project):
    write_list(project, "- [x] a", "- [ ] other")
    bind("s1", "a")
    the_watcher, _ = watcher(tmp_path, FakeApp())
    assert the_watcher.is_finished(idle(cwd=project / "src"))
    assert the_watcher.board_of(idle(cwd=project, since=7)) == board("finished", 7)


def test_a_task_archive_moved_to_a_dated_section_still_counts(tmp_path, project):
    write_list(project, "- [ ] other", "# 2026-12-01", "- [x] a")
    bind("s1", "a")
    assert watcher(tmp_path, FakeApp())[0].is_finished(idle(cwd=project))


@pytest.mark.parametrize("status", ["shell", "busy", "waiting"])
def test_only_an_idle_session_is_finished(tmp_path, project, status):
    write_list(project, "- [x] a")
    bind("s1", "a")
    the_watcher, _ = watcher(tmp_path, FakeApp())
    assert not the_watcher.is_finished(idle(cwd=project, status=status))
    assert the_watcher.board_of(idle(cwd=project, status=status)) == board(fausti_watch.STATUS_QUEUE[status])


def test_a_session_with_no_binding_no_folder_or_no_list_is_not_finished(tmp_path, project):
    write_list(project, "- [x] a")
    the_watcher, _ = watcher(tmp_path, FakeApp())
    assert not the_watcher.is_finished(idle(cwd=project))
    bind("s1", "a")
    assert not the_watcher.is_finished(idle(cwd=None))
    assert not the_watcher.is_finished(idle(session_id=None, cwd=project))
    assert not the_watcher.is_finished(idle(cwd=tmp_path / "elsewhere"))


def test_a_list_that_cannot_be_read_is_not_finished_and_read_again(tmp_path, project):
    write_list(project, "- [x] a")
    (project / "TODO.md").write_bytes(b"# Current\n- [x] a\n- [ ] caf\xe9\n")
    bind("s1", "a")
    the_watcher, _ = watcher(tmp_path, FakeApp())
    assert not the_watcher.is_finished(idle(cwd=project))
    assert the_watcher.finished == {}
    write_list(project, "- [x] a", bump=10**6)
    assert the_watcher.is_finished(idle(cwd=project))


def test_the_tag_is_kept_until_the_list_the_binding_or_the_status_changes(tmp_path, project, monkeypatch):
    write_list(project, "- [x] a")
    bind("s1", "a")
    the_watcher, _ = watcher(tmp_path, FakeApp())
    assert the_watcher.is_finished(idle(cwd=project))
    reads = []
    monkeypatch.setattr(todo, "read_lines", lambda path: reads.append(path) or todo.split_lines(path.read_text()))
    assert the_watcher.is_finished(idle(cwd=project))
    assert reads == []
    write_list(project, "- [ ] a", bump=10**6)
    assert not the_watcher.is_finished(idle(cwd=project))
    assert len(reads) == 1


class Clock:
    def __init__(self, seconds=0.0):
        self.seconds = seconds

    def __call__(self):
        return self.seconds


@pytest.fixture
def closing(tmp_path, project, auto):
    """The auto window, B's session (pid 12) busy on task `a`, which it closes mid-turn, then its turn ends at 50 s:
    the VoiceStick tab of 2026-12-07. Returns (watcher, log, clock, ps), the clock at the turn's end."""
    write_session(tmp_path, 12, "busy", 12, sessionId="s2", cwd=str(project))
    write_list(project, "- [-] a")
    bind("s2", "a")
    clock, ps = Clock(), dict(PS)
    the_watcher, logged = watcher(tmp_path, FakeApp(auto), ps=ps, clock=clock)
    run(the_watcher)
    write_list(project, "- [x] a", bump=10**6)
    write_session(tmp_path, 12, "idle", 50_000, sessionId="s2", cwd=str(project))
    clock.seconds = 50.0
    return the_watcher, logged, clock, ps


def test_auto_selects_a_turn_that_ends_finished_once_its_grace_is_over(closing, auto):
    the_watcher, logged, clock, _ = closing
    run(the_watcher)
    clock.seconds = 50 + FINISHED_GRACE_MS / 1000 - 1
    run(the_watcher)
    assert activated(auto) == {}
    assert logged == ["w1: B to not-working: B A C"]
    clock.seconds += 1
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}
    assert logged[-1] == "w1: auto: focus to B, its turn ended while C was busy"
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}, "one jump per turn ended"


def test_a_turn_that_ends_finished_while_the_watcher_lagged_takes_the_focus_at_once(closing, auto):
    the_watcher, _, clock, _ = closing
    clock.seconds = 50 + FINISHED_GRACE_MS / 1000
    run(the_watcher)
    assert activated(auto) == {"B": [{"order_window_front": False}]}


def test_a_session_that_closes_within_the_grace_takes_no_focus(closing, auto):
    """`/done`: the turn ends finished and its claude is gone a few seconds later."""
    the_watcher, _, clock, ps = closing
    run(the_watcher)
    del ps[12]
    clock.seconds = 50 + FINISHED_GRACE_MS / 1000
    run(the_watcher)
    assert activated(auto) == {}
    assert the_watcher.pending == {"w1": set()}


def test_a_finished_turn_left_while_the_focus_was_off_busy_never_calls_back(tmp_path, closing, auto):
    the_watcher, _, clock, _ = closing
    run(the_watcher)
    write_session(tmp_path, 11, "waiting", 51_000)
    auto.current_tab = auto.tabs[0]  # the user plays A, which waits on them
    run(the_watcher)
    write_session(tmp_path, 11, "busy", 52_000)
    clock.seconds = 50 + FINISHED_GRACE_MS / 1000
    run(the_watcher)
    assert activated(auto) == {}


def test_manual_never_selects_a_turn_that_ends_finished(closing, auto):
    the_watcher, logged, clock, _ = closing
    auto.variables = {"user.faustiMode": "manual"}
    run(the_watcher)
    clock.seconds = 50 + FINISHED_GRACE_MS / 1000
    run(the_watcher)
    assert activated(auto) == {}
    assert logged == ["w1: B to not-working: B A C"]
    assert the_watcher.pending == {"w1": set()}


def test_a_board_whose_tasks_close_stays_in_the_not_working_block(tmp_path, project, three):
    write_session(tmp_path, 12, "idle", 12, sessionId="s1", cwd=str(project))
    write_list(project, "- [-] a")
    bind("s1", "a")
    the_watcher, logged = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    write_list(project, "- [x] a", bump=10**6)
    run(the_watcher)
    assert the_watcher.seen["w1"]["B"] == rank("finished")
    assert three.calls == [] and logged == []


def test_a_tab_with_an_idle_pane_and_a_finished_one_is_idle():
    boards = {"/dev/a": board("finished", 1), "/dev/b": board("idle", 300)}
    assert tab_board(["/dev/a", "/dev/b"], boards) == board("idle", 300)


def test_a_tag_is_forgotten_with_its_session(tmp_path, project, three):
    write_session(tmp_path, 12, "idle", 12, sessionId="s1", cwd=str(project))
    write_list(project, "- [x] a")
    bind("s1", "a")
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    assert set(the_watcher.finished) == {"s1"}
    (tmp_path / "12.json").unlink()
    run(the_watcher)
    assert the_watcher.finished == {}


def test_a_failed_move_is_logged_and_tried_again_next_pass(tmp_path, three):
    the_watcher, logged = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    write_session(tmp_path, 12, "busy", 50)
    three.fail = RuntimeError("tab closed")
    run(the_watcher)
    assert three.calls == []
    assert logged[0].startswith("w1: no move this pass:") and "tab closed" in logged[0]
    three.fail = None
    run(the_watcher)
    assert three.calls == [["A", "C", "B"]]


def test_a_panes_tty_is_read_once_across_passes(tmp_path, three):
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    for _ in range(3):
        run(the_watcher)
    assert [s.reads for t in three.tabs for s in t.sessions] == [1, 1, 1]


def test_a_closed_panes_tty_and_a_closed_windows_record_are_dropped(tmp_path, three):
    other = FakeWindow("w2", [tab("D", 14)])
    app = FakeApp(three, other)
    the_watcher, _ = watcher(tmp_path, app)
    run(the_watcher)
    assert set(the_watcher.placed) == {"w1", "w2"}
    app.terminal_windows = [three]
    three.tabs = three.tabs[:2]
    run(the_watcher)
    assert set(the_watcher.placed) == {"w1"}
    assert set(the_watcher.ttys) == {"A.0", "B.0"}


def test_only_window_leaves_the_other_flagged_windows_alone(tmp_path, three):
    write_session(tmp_path, 14, "idle", 14)
    other = FakeWindow("w2", [tab("D", 14), tab("E", 13)])
    the_watcher, _ = watcher(tmp_path, FakeApp(three, other), only_window="w2")
    run(the_watcher)
    assert set(the_watcher.placed) == {"w2"}


def test_a_pane_split_in_a_tab_gives_the_tab_its_most_urgent_queue(tmp_path, three):
    three.tabs[1] = FakeTab("B", "/dev/ttys012", "/dev/ttys014")
    write_session(tmp_path, 12, "busy", 12)
    write_session(tmp_path, 14, "busy", 14)
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    assert the_watcher.placed["w1"]["B"] == WORKING
    write_session(tmp_path, 14, "waiting", 60)
    run(the_watcher)
    assert the_watcher.placed["w1"]["B"] == NOT_WORKING


class LateSession(FakeSession):
    """A pane read before iTerm2 has set its tty: the answers come in turn, the last one for good."""

    def __init__(self, session_id, answers):
        super().__init__(session_id, None)
        self.answers = list(answers)

    async def async_get_variable(self, name):
        self.reads += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def test_a_pane_with_no_tty_yet_is_asked_again_and_joins_its_queue(tmp_path, three):
    late = FakeTab("D")
    late.sessions = [LateSession("D.0", [None, "/dev/ttys014"])]
    three.tabs.append(late)
    write_session(tmp_path, 14, "busy", 14)
    the_watcher, _ = watcher(tmp_path, FakeApp(three))
    run(the_watcher)
    assert the_watcher.placed["w1"]["D"] is None
    run(the_watcher)
    run(the_watcher)
    assert the_watcher.placed["w1"]["D"] == WORKING
    assert late.sessions[0].reads == 2


# ---- the loop ---------------------------------------------------------------------------------------------------


class FakeState:
    def __init__(self, name):
        self.name = name


class FakeSocket:
    def __init__(self, pid):
        self.pid = pid

    def getsockopt(self, level, option):
        if (level, option) != (fausti_watch.SOL_LOCAL, fausti_watch.LOCAL_PEERPID):
            raise OSError("not asked for the peer pid")
        if self.pid is None:
            raise OSError("not a unix socket")
        return self.pid


class FakeTransport:
    def __init__(self, pid):
        self.socket = FakeSocket(pid)

    def get_extra_info(self, name):
        return self.socket if name == "socket" else None


class FakeWebsocket:
    """`drop()` is the socket going: `state` reads CLOSED and `wait_closed()` returns."""

    def __init__(self, pid=None):
        self.state = FakeState("OPEN")
        self.transport = FakeTransport(pid)
        self.gone = asyncio.Event()
        self.closes = 0

    def drop(self):
        self.state = FakeState("CLOSED")
        self.gone.set()

    async def wait_closed(self):
        await self.gone.wait()

    async def close(self):
        self.closes += 1
        self.drop()


class FakeConnection:
    def __init__(self, pid=None):
        self.websocket = FakeWebsocket(pid)


REGISTERED_LINE = "FaustiMode's status bar component is registered"
LOAD_LINE = "the load status bar component is registered"


def watch(monkeypatch, tmp_path, each_pass, connection=None, seconds=0, getting_app=None, registering=None,
          registered=None, every_line=None, loading=None, loaded=None, **reconnect):
    """Run async_watch (by default with no wait between passes); `each_pass(connection, n)` stands for the nth pass,
    on whichever connection is current, `getting_app(connection, n)`, when given, for the RPCs that fetch the nth
    connection's app, and `registering(connection, n)` for the nth registration of the status bar component, whose
    (connection, app) go into `registered` when it is a list; `loading` and `loaded` are the same for the load
    component's, which gets the connection alone. `reconnect` goes to async_watch as it is (connect, is_alive,
    delays); without it the call is the one the loop had before reconnecting was built. Returns (passes, log lines
    but the registrations', the connections watched); `every_line`, a list, gets them all."""
    connection = connection or FakeConnection()
    watched, apps, registrations, loads = [], [], [], []

    async def async_get_app(current):
        watched.append(current)
        if getting_app:
            await getting_app(current, len(watched))
        apps.append(FakeApp())
        return apps[-1]

    async def register_bar(current, app, log):
        registrations.append((current, app))
        assert log == logged.append
        if registering:
            await registering(current, len(registrations))

    async def register_load(current, log):
        loads.append(current)
        assert log == logged.append
        if loading:
            await loading(current, len(loads))

    async def fake_pass(the_watcher):
        assert the_watcher.app is apps[-1], "a pass runs on the app its connection fetched"
        calls.append(len(calls) + 1)
        await each_pass(watched[-1], len(calls))

    calls, logged = [], []
    monkeypatch.setitem(sys.modules, "iterm2", type(sys)("iterm2"))
    monkeypatch.setattr(sys.modules["iterm2"], "async_get_app", async_get_app, raising=False)
    monkeypatch.setattr(Watcher, "async_pass", fake_pass)
    asyncio.run(asyncio.wait_for(fausti_watch.async_watch(
        connection, tmp_path, seconds=seconds, log=logged.append, register_bar=register_bar,
        register_load=register_load, **reconnect), 5))
    if registered is not None:
        registered.extend(registrations)
    if loaded is not None:
        loaded.extend(loads)
    if every_line is not None:
        every_line.extend(logged)
    return calls, [line for line in logged if line not in (REGISTERED_LINE, LOAD_LINE)], watched


CLOSED_LINE = "the connection to iTerm2 closed"
UNKNOWN_LINE = "the connection to iTerm2 closed and which iTerm2 served it is unknown: no more passes"


def test_the_loop_runs_until_the_connection_closes_then_returns(monkeypatch, tmp_path):
    async def close_on_the_third(connection, n):
        if n == 3:
            connection.websocket.state = FakeState("CLOSED")

    assert watch(monkeypatch, tmp_path, close_on_the_third)[:2] == ([1, 2, 3], [CLOSED_LINE, UNKNOWN_LINE])


def test_a_failed_pass_is_logged_and_the_next_one_runs(monkeypatch, tmp_path):
    async def fail_twice_then_close(connection, n):
        if n == 3:
            connection.websocket.state = FakeState("CLOSED")
            return
        raise RuntimeError("boom")

    calls, logged, _ = watch(monkeypatch, tmp_path, fail_twice_then_close)
    assert calls == [1, 2, 3]
    assert [line.startswith("pass failed:") and "boom" in line for line in logged[:2]] == [True, True]
    assert logged[2:] == [CLOSED_LINE, UNKNOWN_LINE]


def test_a_pass_that_fails_because_the_connection_went_is_not_logged_as_a_failure(monkeypatch, tmp_path):
    async def gone(connection, n):
        connection.websocket.state = FakeState("CLOSING")
        raise ConnectionError("gone")

    assert watch(monkeypatch, tmp_path, gone)[:2] == ([1], [CLOSED_LINE, UNKNOWN_LINE])


def test_a_pass_left_waiting_on_iterm2_by_a_drop_is_cancelled_and_the_loop_ends(monkeypatch, tmp_path):
    """The library never answers an RPC whose socket went: before wait_closed() was raced, this pass hung forever."""
    cancelled = []

    async def stuck_on_an_rpc(connection, n):
        asyncio.get_running_loop().call_soon(connection.websocket.drop)
        try:
            await asyncio.get_running_loop().create_future()  # the answer that never comes
        except asyncio.CancelledError:
            cancelled.append(n)
            raise

    assert watch(monkeypatch, tmp_path, stuck_on_an_rpc)[:2] == ([1], [CLOSED_LINE, UNKNOWN_LINE])
    assert cancelled == [1]


def test_a_drop_during_the_wait_between_passes_ends_it_at_once(monkeypatch, tmp_path):
    async def drop_soon(connection, _n):
        asyncio.get_running_loop().call_later(0.05, connection.websocket.drop)

    # a minute between passes, and `watch` gives up after 5 s: only the drop can end the wait in time
    assert watch(monkeypatch, tmp_path, drop_soon, seconds=60)[:2] == ([1], [CLOSED_LINE, UNKNOWN_LINE])


def drop_on(*passes):
    async def each_pass(connection, n):
        if n in passes:
            connection.websocket.drop()
    return each_pass


def answers(*values):
    """A callable that returns `values` in turn (an exception is raised), then the last one again."""
    left = list(values)

    def answer(*_args):
        value = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(value, Exception):
            raise value
        return value
    return answer


class connector:  # noqa: N801 (used like the function it stands for)
    """A fake `connect`: each call returns (or raises) the next outcome; `calls` counts them."""

    def __init__(self, *outcomes):
        self.pick = answers(*outcomes)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return self.pick()


def test_after_a_drop_it_reconnects_to_the_same_iterm2_and_goes_on_with_a_new_watcher(monkeypatch, tmp_path):
    first, second = FakeConnection(500), FakeConnection(500)
    calls, logged, watched = watch(monkeypatch, tmp_path, drop_on(2, 4), first, connect=connector(second),
                                   is_alive=answers(True, False), delays=(0, 0))
    assert calls == [1, 2, 3, 4]
    assert watched == [first, second]
    assert logged == [CLOSED_LINE, "reconnected to iTerm2 (500)", CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_a_drop_while_a_new_connection_fetches_its_app_is_a_drop_too(monkeypatch, tmp_path):
    """The app's first fetch is RPCs too: before it was raced, a drop there hung the watcher on its new connection."""
    cancelled = []

    async def stuck_on_the_second(connection, n):
        if n == 2:
            asyncio.get_running_loop().call_soon(connection.websocket.drop)
            try:
                await asyncio.get_running_loop().create_future()  # the answer that never comes
            except asyncio.CancelledError:
                cancelled.append(n)
                raise

    first, second = FakeConnection(500), FakeConnection(500)
    calls, logged, watched = watch(monkeypatch, tmp_path, drop_on(1), first, getting_app=stuck_on_the_second,
                                   connect=connector(second), is_alive=answers(True, False), delays=(0, 0))
    assert (calls, watched, cancelled) == ([1], [first, second], [2])
    assert logged == [CLOSED_LINE, "reconnected to iTerm2 (500)", CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_each_connection_registers_the_status_bar_component_with_its_own_app_before_its_first_pass(
        monkeypatch, tmp_path):
    """A registration ends with its connection, so a reconnect registers again, on the new connection's app."""
    events, registered, every_line = [], [], []

    async def each_pass(connection, n):
        events.append(f"pass {n}")
        if n in (2, 4):
            connection.websocket.drop()

    async def registering(_connection, n):
        events.append(f"register {n}")

    first, second = FakeConnection(500), FakeConnection(500)
    _, _, watched = watch(monkeypatch, tmp_path, each_pass, first, registering=registering, registered=registered,
                          every_line=every_line, connect=connector(second), is_alive=answers(True, False),
                          delays=(0, 0))
    assert events == ["register 1", "pass 1", "pass 2", "register 2", "pass 3", "pass 4"]
    assert [connection for connection, _ in registered] == watched == [first, second]
    assert registered[0][1] is not registered[1][1]
    assert every_line.count(REGISTERED_LINE) == 2 and every_line[0] == REGISTERED_LINE


def test_each_connections_watcher_gets_a_painter_of_its_own_on_that_connection(monkeypatch, tmp_path):
    made = []

    def painter(connection, log):
        made.append(connection)
        return FakePainter()

    first, second = FakeConnection(500), FakeConnection(500)
    _, _, watched = watch(monkeypatch, tmp_path, drop_on(1, 2), first, connect=connector(second),
                          is_alive=answers(True, False), delays=(0, 0), painter=painter)
    assert made == watched == [first, second]


def test_the_watch_paints_through_iterm2s_profile_calls_by_default():
    assert inspect.signature(fausti_watch.async_watch).parameters["painter"].default is fausti_watch.fausti_bar.rpc_painter


def test_a_registration_that_fails_is_logged_and_the_tabs_are_ordered_all_the_same(monkeypatch, tmp_path):
    async def refused(_connection, _n):
        raise RuntimeError("no API")

    every_line = []
    calls, logged, _ = watch(monkeypatch, tmp_path, drop_on(2), registering=refused, every_line=every_line)
    assert calls == [1, 2]
    assert logged == ["the status bar component is not registered: RuntimeError: no API", CLOSED_LINE, UNKNOWN_LINE]
    assert REGISTERED_LINE not in every_line


def test_each_connection_registers_the_load_component_after_faustimodes_and_before_the_passes(monkeypatch, tmp_path):
    events, loaded, every_line = [], [], []

    async def each_pass(connection, n):
        events.append(f"pass {n}")
        if n in (1, 2):
            connection.websocket.drop()

    async def registering(_connection, n):
        events.append(f"register {n}")

    async def loading(_connection, n):
        events.append(f"load {n}")

    first, second = FakeConnection(500), FakeConnection(500)
    _, logged, watched = watch(monkeypatch, tmp_path, each_pass, first, registering=registering, loading=loading,
                               loaded=loaded, every_line=every_line, connect=connector(second),
                               is_alive=answers(True, False), delays=(0, 0))
    assert events == ["register 1", "load 1", "pass 1", "register 2", "load 2", "pass 2"]
    assert loaded == watched == [first, second]
    assert every_line.count(LOAD_LINE) == 2
    assert logged == [CLOSED_LINE, "reconnected to iTerm2 (500)", CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_a_load_registration_that_fails_is_logged_and_the_tabs_are_ordered_all_the_same(monkeypatch, tmp_path):
    async def refused(_connection, _n):
        raise RuntimeError("no API")

    every_line = []
    calls, logged, _ = watch(monkeypatch, tmp_path, drop_on(2), loading=refused, every_line=every_line)
    assert calls == [1, 2]
    assert logged == ["the load status bar component is not registered: RuntimeError: no API", CLOSED_LINE,
                      UNKNOWN_LINE]
    assert REGISTERED_LINE in every_line and LOAD_LINE not in every_line


def test_the_load_registration_is_load_bars_by_default(monkeypatch):
    from todonauta import load_bar

    calls, logged = [], []

    async def register(connection, log):
        calls.append((connection, log))

    connection = FakeConnection()
    monkeypatch.setattr(load_bar, "async_register", register)
    asyncio.run(fausti_watch.async_register_load(connection, logged.append))
    assert calls == [(connection, logged.append)]
    assert logged == [LOAD_LINE]


def test_a_registration_left_waiting_by_a_drop_is_cancelled_and_the_next_connection_registers(monkeypatch, tmp_path):
    cancelled = []

    async def stuck_on_the_first(connection, n):
        if n == 1:
            asyncio.get_running_loop().call_soon(connection.websocket.drop)
            try:
                await asyncio.get_running_loop().create_future()  # the answer that never comes
            except asyncio.CancelledError:
                cancelled.append(n)
                raise

    first, second = FakeConnection(500), FakeConnection(500)
    registered = []
    calls, logged, watched = watch(monkeypatch, tmp_path, drop_on(1), first, registering=stuck_on_the_first,
                                   registered=registered, connect=connector(second), is_alive=answers(True, False),
                                   delays=(0, 0))
    assert (calls, cancelled, watched) == ([1], [1], [first, second])
    assert [connection for connection, _ in registered] == [first, second]
    assert logged == [CLOSED_LINE, "reconnected to iTerm2 (500)", CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_an_app_fetch_that_fails_because_the_connection_went_is_a_drop_and_any_other_failure_is_raised(
        monkeypatch, tmp_path):
    async def gone(connection, _n):
        connection.websocket.state = FakeState("CLOSED")
        raise ConnectionError("gone")

    assert watch(monkeypatch, tmp_path, drop_on(1), getting_app=gone)[:2] == ([], [CLOSED_LINE, UNKNOWN_LINE])

    async def broken(_connection, _n):
        raise RuntimeError("not a drop")

    with pytest.raises(RuntimeError, match="not a drop"):
        watch(monkeypatch, tmp_path, drop_on(1), getting_app=broken)


def test_an_iterm2_that_quit_is_not_asked_again(monkeypatch, tmp_path):
    connect = connector(FakeConnection(500))
    _, logged, _ = watch(monkeypatch, tmp_path, drop_on(1), FakeConnection(500), connect=connect,
                         is_alive=answers(False), delays=(0,))
    assert connect.calls == 0
    assert logged == [CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_another_iterm2_answering_ends_the_watch_and_its_connection_is_closed(monkeypatch, tmp_path):
    other = FakeConnection(777)
    _, logged, watched = watch(monkeypatch, tmp_path, drop_on(1), FakeConnection(500), connect=connector(other),
                               is_alive=answers(True), delays=(0,))
    assert len(watched) == 1 and other.websocket.closes == 1
    assert logged == [CLOSED_LINE, "iTerm2 (500) went and 777 answered: no more passes (it runs its own copy)"]


def test_an_unknown_iterm2_ends_the_watch_without_reconnecting(monkeypatch, tmp_path):
    connect = connector(FakeConnection(500))
    _, logged, _ = watch(monkeypatch, tmp_path, drop_on(1), FakeConnection(None), connect=connect,
                         is_alive=answers(True), delays=(0,))
    assert connect.calls == 0 and logged == [CLOSED_LINE, UNKNOWN_LINE]


def test_a_refused_reconnect_is_tried_again_then_given_up(monkeypatch, tmp_path):
    connect = connector(ConnectionRefusedError("no API"))
    _, logged, watched = watch(monkeypatch, tmp_path, drop_on(1), FakeConnection(500), connect=connect,
                               is_alive=answers(True), delays=(0, 0, 0))
    assert connect.calls == 3 and len(watched) == 1
    assert logged == [CLOSED_LINE] + ["reconnecting to iTerm2 (500) failed: ConnectionRefusedError('no API')"] * 3 + [
        "iTerm2 (500) refused 3 reconnects: no more passes"]


def test_a_reconnect_refused_once_then_answered_goes_on(monkeypatch, tmp_path):
    second = FakeConnection(500)
    connect = connector(ConnectionRefusedError("not yet"), second)
    calls, logged, watched = watch(monkeypatch, tmp_path, drop_on(1, 2), FakeConnection(500), connect=connect,
                                   is_alive=answers(True, True, False), delays=(0, 0, 0))
    assert calls == [1, 2] and watched[1:] == [second]
    assert logged == [CLOSED_LINE, "reconnecting to iTerm2 (500) failed: ConnectionRefusedError('not yet')",
                      "reconnected to iTerm2 (500)", CLOSED_LINE, "iTerm2 (500) quit: no more passes"]


def test_the_iterm2_pid_is_the_sockets_peer_and_none_when_it_cannot_be_read():
    assert fausti_watch.iterm_pid(FakeConnection(500)) == 500
    assert fausti_watch.iterm_pid(FakeConnection(None)) is None
    assert fausti_watch.iterm_pid(object()) is None
    assert fausti_watch.iterm_pid(type("C", (), {"websocket": None})()) is None


def test_alive_tells_a_running_pid_from_a_reaped_one():
    assert fausti_watch.alive(os.getpid())
    done = subprocess.Popen(["true"])
    done.wait()
    assert not fausti_watch.alive(done.pid)


def test_connecting_again_forgets_the_librarys_app_first(monkeypatch):
    iterm2 = pytest.importorskip("iterm2")
    made = object()

    async def async_create():
        assert iterm2.App.instance is None, "the old App would still answer async_get_app"
        return made

    monkeypatch.setattr(iterm2.App, "instance", object())
    monkeypatch.setattr(iterm2.Connection, "async_create", staticmethod(async_create))
    assert asyncio.run(fausti_watch.async_connect()) is made


@pytest.mark.parametrize("connection", [object(), type("C", (), {"websocket": None})()])
def test_a_connection_with_no_websocket_state_reads_as_open(connection):
    assert fausti_watch.connection_closed(connection) is False


# ---- the module and the real library ----------------------------------------------------------------------------


def test_importing_the_module_does_not_load_iterm2():
    done = subprocess.run([sys.executable, "-c", "import sys, todonauta.fausti_watch; print('iterm2' in sys.modules)"],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout == "False\n", done.stderr


def test_without_the_library_it_says_which_extra_to_install(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "iterm2", None)
    assert fausti_watch.main([]) == 1
    err = capsys.readouterr().err
    assert "uv tool install 'todonauta[iterm2]'" in err and "pip install 'todonauta[iterm2]'" in err


def test_the_help_names_the_flag_and_the_blocks(capsys):
    with pytest.raises(SystemExit) as done:
        fausti_watch.main(["--help"])
    assert done.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "tn fausti manual" in out and "two blocks" in out and "first tab to stop working" in out


def test_every_call_the_fakes_stand_for_exists_in_iterm2():
    iterm2 = pytest.importorskip("iterm2")
    assert callable(iterm2.async_get_app)
    for cls, names in ((iterm2.Window, ("async_get_variable", "async_set_tabs", "async_activate")),
                       (iterm2.Tab, ("async_activate",)),
                       (iterm2.App, ("async_activate",)),
                       (iterm2.Session, ("async_get_variable",))):
        for name in names:
            assert callable(getattr(cls, name)), f"{cls.__name__}.{name}"
    assert "order_window_front" in inspect.signature(iterm2.Tab.async_activate).parameters
    assert {"raise_all_windows", "ignoring_other_apps"} <= set(inspect.signature(iterm2.App.async_activate).parameters)
    # the raise reads these two plain attributes, which the library keeps from its focus notifications
    source = inspect.getsource(iterm2.App)
    assert "self.app_active = sub_notif.application_active" in source and "self.current_terminal_window_id" in source
    from iterm2.app import invalidate_app
    from websockets.legacy.protocol import WebSocketCommonProtocol
    from websockets.protocol import State

    assert {"CLOSING", "CLOSED"} <= {state.name for state in State}
    assert "self.state = State.CLOSING" in inspect.getsource(WebSocketCommonProtocol)
    assert inspect.iscoroutinefunction(WebSocketCommonProtocol.wait_closed)
    assert inspect.iscoroutinefunction(iterm2.Connection.async_create) and callable(invalidate_app)
    # the App is one per process, kept across connections: why a reconnect forgets it first
    assert "if App.instance is None" in inspect.getsource(iterm2.async_get_app)
    for cls, names in ((iterm2.App, ("terminal_windows",)),
                       (iterm2.Window, ("window_id", "tabs", "current_tab")),
                       (iterm2.Tab, ("tab_id", "sessions", "all_sessions", "minimized_sessions")),
                       (iterm2.Session, ("session_id",))):
        for name in names:
            assert isinstance(getattr(cls, name), property), f"{cls.__name__}.{name}"
