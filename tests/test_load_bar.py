"""The load status bar component (`todonauta.load_bar`): the count runs on session files in a tmp folder and fake
processes, the process reader on this Mac's libproc, and the registration through the real iterm2 library down to the
message it would send."""

import asyncio
import base64
import ctypes
import json
import os
import signal
import subprocess
import sys
import time

import pytest
from test_fausti_bar import Captured, patch_rpc_call

from todonauta import load_bar
from todonauta.fausti_watch import Process

START = "Tue Dec  8 01:38:48 2026"


def write(folder, pid, status, kind="interactive", started: str | None = START):
    data = {"pid": pid, "sessionId": f"s{pid}", "cwd": "/tmp", "kind": kind, "status": status,
            "statusUpdatedAt": 1796693933301}
    if started is not None:
        data["procStart"] = started
    (folder / f"{pid}.json").write_text(json.dumps(data))


def reader(table):
    return lambda pid: table.get(pid)


def test_the_load_is_the_busy_sessions_over_every_running_one(tmp_path):
    for pid, status in ((1, "busy"), (2, "busy"), (3, "idle"), (4, "shell"), (5, "waiting")):
        write(tmp_path, pid, status)
    table = {pid: Process("", "S", START) for pid in range(1, 6)}
    assert load_bar.load(tmp_path, reader(table)) == (2, 5, 1)


def test_the_parked_are_the_running_sessions_idle_with_a_command_left_running_in_the_background(tmp_path):
    for pid, status in ((1, "shell"), (2, "shell"), (3, "shell"), (4, "idle"), (5, "busy")):
        write(tmp_path, pid, status)
    write(tmp_path, 6, "shell", kind="bg")  # a spare, not a session
    table = {1: Process("", "S", START), 2: Process("", "T", START),  # stopped with Ctrl+Z: no session
             4: Process("", "S", START), 5: Process("", "S", START), 6: Process("", "S", START)}  # 3: gone
    assert load_bar.load(tmp_path, reader(table)) == (1, 3, 1)


def test_only_a_session_whose_claude_runs_counts(tmp_path):
    write(tmp_path, 1, "busy")  # runs
    write(tmp_path, 2, "busy")  # gone: no process
    write(tmp_path, 3, "busy")  # stopped with Ctrl+Z
    write(tmp_path, 4, "busy")  # its pid taken by a later process
    write(tmp_path, 5, "idle", started=None)  # no procStart: taken on its pid alone
    table = {1: Process("", "S", START), 3: Process("", "T", START),
             4: Process("", "S", "Tue Dec  8 09:00:00 2026"), 5: Process("", "S", "Mon Dec  7 10:00:00 2026")}
    assert load_bar.load(tmp_path, reader(table)) == (1, 2, 0)


def test_background_sessions_and_unknown_statuses_are_not_counted(tmp_path):
    write(tmp_path, 1, "busy")
    write(tmp_path, 2, "busy", kind="bg")  # a spare Claude Code keeps warm, or a background job
    write(tmp_path, 3, "compacting")
    (tmp_path / "4.json").write_text("{half")
    table = {pid: Process("", "S", START) for pid in range(1, 5)}
    assert load_bar.load(tmp_path, reader(table)) == (1, 1, 0)


def test_no_session_reads_zero_over_zero(tmp_path):
    assert load_bar.load(tmp_path, reader({})) == (0, 0, 0)
    assert load_bar.load(tmp_path / "missing", reader({})) == (0, 0, 0)


def test_only_the_session_pids_are_read(tmp_path):
    asked = []

    def read(pid):
        asked.append(pid)
        return Process("", "S", START)

    write(tmp_path, 7, "busy")
    write(tmp_path, 9, "idle")
    load_bar.load(tmp_path, read)
    assert sorted(asked) == [7, 9]


def test_the_item_shows_a_cell_a_session_filled_for_each_working_one_then_the_numbers_longest_text_first():
    assert load_bar.label(4, 9) == ["●●●●○○○○○ 4/9", "4/9"]
    assert load_bar.label(0, 3) == ["○○○ 0/3", "0/3"]
    assert load_bar.label(12, 12) == ["●" * 12 + " 12/12", "12/12"]


def test_no_session_shows_the_numbers_alone():
    assert load_bar.label(0, 0) == ["0/0"]


@pytest.mark.parametrize("working, total, filled", [(15, 30, 6), (1, 30, 1), (29, 30, 11), (30, 30, 12), (0, 30, 0),
                                                    (7, 13, 6)])
def test_past_twelve_sessions_the_bar_is_scaled_never_empty_while_one_works_nor_full_while_one_does_not(
        working, total, filled):
    bar = load_bar.gauge(working, total)
    assert bar == "●" * filled + "○" * (12 - filled)


@pytest.mark.parametrize("working, total", [(4, 9), (0, 3), (12, 12), (15, 30), (0, 30), (0, 0)])
def test_the_idle_cells_blink_to_a_blank_as_wide_and_nothing_else_changes(working, total):
    shown, hidden = load_bar.label(working, total), load_bar.label(working, total, idle=False)
    assert [len(text) for text in hidden] == [len(text) for text in shown]
    for text_shown, text_hidden in zip(shown, hidden):
        assert text_hidden == text_shown.replace("○", " ")


def test_a_session_idle_with_a_command_running_is_a_disc_with_a_core_between_the_working_cells_and_the_idle_ones():
    assert load_bar.label(2, 8, parked=3) == ["●●◉◉◉○○○ 2/8", "2/8"]
    assert load_bar.label(0, 3, parked=3) == ["◉◉◉ 0/3", "0/3"]
    assert load_bar.label(1, 2, parked=1) == ["●◉ 1/2", "1/2"]
    assert load_bar.label(4, 9) == load_bar.label(4, 9, parked=0)  # none parked: as before


@pytest.mark.parametrize("working, total, parked", [(2, 8, 3), (0, 3, 3), (0, 3, 1), (1, 2, 1), (4, 12, 5),
                                                    (3, 30, 10), (0, 30, 29), (28, 30, 1)])
def test_the_parked_cells_do_not_blink_and_nothing_else_changes_but_the_idle_ones(working, total, parked):
    shown = load_bar.label(working, total, parked=parked)
    hidden = load_bar.label(working, total, idle=False, parked=parked)
    assert [len(text) for text in hidden] == [len(text) for text in shown]
    for text_shown, text_hidden in zip(shown, hidden):
        assert text_hidden == text_shown.replace("○", " ")


@pytest.mark.parametrize("working, total, parked, filled, held", [
    (0, 13, 13, 0, 12),  # a cell a session up to 12, scaled past it
    (6, 13, 3, 6, 3),
    (0, 30, 15, 0, 6),
    (15, 30, 15, 6, 6),  # the bar is full of the two kinds, no idle cell left
    (0, 30, 1, 0, 1),  # never none while one is parked
    (0, 30, 29, 0, 11),  # nor all while one is idle
    (0, 30, 30, 0, 12),
    (29, 30, 1, 11, 1),
    (28, 30, 1, 11, 0),  # the last cell is for the idle one when a parked and an idle one share it
])
def test_past_twelve_sessions_the_parked_cells_are_scaled_among_the_rest(working, total, parked, filled, held):
    bar = load_bar.gauge(working, total, parked=parked)
    assert bar == "●" * filled + "◉" * held + "○" * (12 - filled - held)


def test_hidden_cells_with_none_working_leave_the_numbers_where_they_were():
    assert load_bar.label(0, 3, idle=False) == ["    0/3", "0/3"]
    assert load_bar.label(2, 5, idle=False) == ["●●    2/5", "2/5"]


def test_the_idle_cells_show_for_one_blink_then_hide_for_one():
    assert load_bar.BLINK == 1.0
    assert [load_bar.idle_shown(t) for t in (100.0, 100.4, 100.99, 101.0, 101.7, 102.0)] == [
        True, True, True, False, False, True]


def test_a_bar_is_called_twice_a_frame_so_a_late_call_skips_none():
    assert load_bar.CADENCE == load_bar.BLINK / 2


# ---- the meter: one read for the bars of every window ------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_a_count_read_within_fresh_seconds_is_answered_again_and_a_later_call_reads_anew():
    reads, clock = [], Clock()

    def read():
        reads.append(clock.now)
        return (len(reads), 5, 0)

    meter = load_bar.Meter(read, fresh=1.0, clock=clock)
    assert [meter.value(), meter.value()] == [(1, 5, 0), (1, 5, 0)]
    clock.now += 0.9
    assert meter.value() == (1, 5, 0)
    clock.now += 0.1
    assert meter.value() == (2, 5, 0)
    assert reads == [100.0, 101.0]


def test_a_failed_read_is_not_kept():
    answers = [OSError("gone"), (1, 2, 0)]

    def read():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    meter = load_bar.Meter(read, clock=Clock())
    with pytest.raises(OSError):
        meter.value()
    assert meter.value() == (1, 2, 0)


# ---- the process reader, on this Mac ----------------------------------------------------------------------------


def test_the_record_is_struct_proc_bsdinfos_136_bytes():
    assert ctypes.sizeof(load_bar._BsdInfo) == 136


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS's")
def test_a_running_process_reads_as_ps_lists_it():
    pid = os.getpid()
    listed = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True,
                            env={**os.environ, "LC_ALL": "C"}).stdout
    process = load_bar.read_process(pid)
    assert process is not None
    assert process.stat == "S" and process.started.split() == listed.split()


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS's")
def test_a_stopped_process_reads_as_stopped_and_one_that_ended_reads_as_none():
    child = subprocess.Popen(["sleep", "30"])
    try:
        process = load_bar.read_process(child.pid)
        assert process is not None and process.stat == "S"
        os.kill(child.pid, signal.SIGSTOP)  # Ctrl+Z's state (19 is SIGCONT on macOS)
        for _ in range(200):
            process = load_bar.read_process(child.pid)
            if process is not None and process.stat == "T":
                break
            time.sleep(0.01)
        assert process is not None and process.stat == "T"
    finally:
        child.kill()
        child.wait()
    assert load_bar.read_process(child.pid) is None


# ---- the registration, through the real library -----------------------------------------------------------------


class FakeMeter:
    def __init__(self, *answers):
        self.answers = list(answers)

    def value(self):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def register(monkeypatch, *answers, clock=lambda: 100.0):
    pytest.importorskip("iterm2")
    captured, logged = Captured(monkeypatch), []
    asyncio.run(load_bar.async_register(object(), logged.append, FakeMeter(*answers), clock))
    return captured, logged


def test_it_registers_one_component_called_again_every_half_second_and_no_click_handler(monkeypatch):
    """iTerm2 3.7.10beta3 dies on a popover request for a view with no window (ADR-061, 2026-12-13): the click stays off."""
    captured, _ = register(monkeypatch, (1, 2, 0))
    [bar] = captured.requests
    attributes = bar.status_bar_component_attributes
    assert (bar.name, [a.name for a in bar.arguments], list(bar.defaults)) == (load_bar.FUNCTION, ["knobs"], [])
    assert (attributes.unique_identifier, attributes.short_description) == ("todonauta.load", "Claude load")
    assert attributes.update_cadence == load_bar.CADENCE == 0.5


def test_it_registers_the_click_handler_iterm2_finds_by_the_ids_name_when_the_click_is_on(monkeypatch):
    monkeypatch.setattr(load_bar, "CLICK_POPOVER", True)
    captured, _ = register(monkeypatch, (1, 2, 0))
    bar, click_rpc = captured.requests
    assert bar.name == load_bar.FUNCTION
    assert click_rpc.name == "__todonauta_load__on_click"
    assert [a.name for a in click_rpc.arguments] == ["session_id"]


def test_a_click_changes_nothing_in_the_saved_layout_entry(monkeypatch):
    """The click RPC is found by the id's name, so the registration an item saves in a profile's layout (the frozen copy
    in `iterm_tab_count`) keeps the shape of before the popover: plain text, the exemplar, 0.5 s, `knobs` alone."""
    monkeypatch.setattr(load_bar, "CLICK_POPOVER", True)
    register(monkeypatch, (1, 2, 0))
    saved = base64.b64decode(load_bar.layout_entry()["configuration"]["registration request v2"])
    from iterm2 import api_pb2

    request = api_pb2.RPCRegistrationRequest.FromString(saved)
    attributes = request.status_bar_component_attributes
    assert (attributes.format, attributes.exemplar, attributes.update_cadence) == (0, load_bar.EXEMPLAR, 0.5)
    assert [a.name for a in request.arguments] == ["knobs"]


def test_the_layout_entry_holds_the_request_the_library_sends(monkeypatch):
    captured, _ = register(monkeypatch, (1, 2, 0))
    entry = load_bar.layout_entry({"base: priority": 5})
    assert entry["class"] == "iTermStatusBarRPCProvidedTextComponent"
    assert entry["configuration"]["knobs"] == {"base: priority": 5}
    assert base64.b64decode(entry["configuration"]["registration request v2"]) == captured.requests[0].SerializeToString()


def test_the_bar_answers_with_the_meters_load(monkeypatch):
    captured, logged = register(monkeypatch, (3, 8, 0))
    captured.call(0, "r1", knobs="{}")
    assert captured.results == [("r1", False, ["●●●○○○○○ 3/8", "3/8"])]
    assert logged == []


def test_the_bar_hides_the_idle_cells_on_the_clocks_odd_frames(monkeypatch):
    clock = Clock()
    captured, _ = register(monkeypatch, (3, 8, 0), clock=clock)
    for when in (100.2, 100.7, 101.2, 101.7, 102.2):
        clock.now = when
        captured.call(0, f"r{when}", knobs="{}")
    shown, hidden = ["●●●○○○○○ 3/8", "3/8"], ["●●●      3/8", "3/8"]
    assert [value for _, _, value in captured.results] == [shown, shown, hidden, hidden, shown]


def test_the_bar_shows_the_parked_cells_in_both_frames_of_the_blink(monkeypatch):
    clock = Clock()
    captured, _ = register(monkeypatch, (2, 8, 3), clock=clock)
    for when in (100.2, 101.2):
        clock.now = when
        captured.call(0, f"r{when}", knobs="{}")
    shown, hidden = ["●●◉◉◉○○○ 2/8", "2/8"], ["●●◉◉◉    2/8", "2/8"]
    assert [value for _, _, value in captured.results] == [shown, hidden]


def test_a_failed_read_shows_a_question_mark_and_is_logged_once_while_it_fails_the_same_way(monkeypatch):
    gone = OSError("gone")
    captured, logged = register(monkeypatch, gone, gone, (1, 4, 0), gone)
    for n in range(4):
        captured.call(0, f"r{n}", knobs="{}")
    unknown = ["Load ?", "?"]
    assert [value for _, _, value in captured.results] == [unknown, unknown, ["●○○○ 1/4", "1/4"], unknown]
    assert logged == ["load: reading the sessions failed: OSError: gone"] * 2


# ---- the popover ------------------------------------------------------------------------------------------------

NOW = 1796700000.0  # wall-clock seconds


def held(status, cwd, seconds_ago, pid=1):
    """The session a file would give: `status` since `seconds_ago` before NOW."""
    from todonauta.fausti_watch import STATUS_QUEUE, QUEUES, Board, Session

    return Session(Board(QUEUES.index(STATUS_QUEUE[status]), int((NOW - seconds_ago) * 1000)), status, f"s{pid}", cwd, START)


@pytest.mark.parametrize("seconds, text", [(-5, "0s"), (0, "0s"), (59.9, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h 00m"),
                                           (3900, "1h 05m"), (86399, "23h 59m"), (86400, "1d 0h"), (200000, "2d 7h")])
def test_a_time_is_worded_in_its_biggest_units_and_never_negative(seconds, text):
    assert load_bar.age(seconds) == text


def test_a_folder_is_the_last_part_of_the_working_directory():
    assert load_bar.folder("/home/me/code/TodoNauta") == "TodoNauta"
    assert load_bar.folder("/home/me/code/TodoNauta/") == "TodoNauta"
    assert load_bar.folder("/") == "/"
    assert load_bar.folder(None) == "?"


def test_the_rows_are_grouped_by_status_in_the_popovers_order_and_the_longest_in_a_status_comes_first():
    live = {1: held("idle", "/p/Idle", 90), 2: held("busy", "/p/New", 30), 3: held("shell", "/p/Shell", 7200),
            4: held("busy", "/p/Old", 3700), 5: held("waiting", "/p/Waits", 400), 6: held("idle", "/p/Older", 9000)}
    assert load_bar.popover_rows(live, NOW) == [
        ("busy", "●", [("Old", "1h 01m"), ("New", "30s")]),
        ("waiting", "○", [("Waits", "6m")]),
        ("idle", "○", [("Older", "2h 30m"), ("Idle", "1m")]),
        ("shell", "◉", [("Shell", "2h 00m")]),
    ]


def test_the_page_holds_each_section_with_its_count_and_every_row():
    live = {1: held("busy", "/p/A", 5), 2: held("busy", "/p/B", 125), 3: held("shell", "/p/C", 61, pid=3)}
    page = load_bar.popover_html(live, NOW)
    assert page.startswith("<!doctype html>")
    assert "Working (2)" in page and "Idle, command running (1)" in page
    assert "Waiting for you" not in page and ">Idle (" not in page, "a status with no session has no section"
    assert page.index("<td>B</td>") < page.index("<td>A</td>") < page.index("<td>C</td>")
    assert '<td class="age">2m</td>' in page and '<td class="age">1m</td>' in page and '<td class="age">5s</td>' in page


def test_a_folder_name_is_escaped_in_the_page():
    page = load_bar.popover_html({1: held("busy", "/p/<img src=x onerror=alert(1)>&co", 1)}, NOW)
    assert "<img" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;&amp;co" in page


def test_no_session_says_so_in_the_page():
    page = load_bar.popover_html({}, NOW)
    assert "No Claude Code session runs." in page and "<table>" not in page


def test_the_popovers_height_follows_the_sessions_within_its_bounds():
    low, high = load_bar.POPOVER_HEIGHTS
    assert load_bar.popover_height({}) == low
    live = {n: held("busy", "/p/x", 1, pid=n) for n in range(60)}
    assert load_bar.popover_height(live) == high
    few = {1: held("busy", "/p/a", 1), 2: held("busy", "/p/b", 1, pid=2), 3: held("idle", "/p/c", 1, pid=3)}
    assert low < load_bar.popover_height(few) < high


def test_live_sessions_are_the_files_whose_claude_runs(tmp_path):
    write(tmp_path, 1, "busy")
    write(tmp_path, 2, "idle")
    write(tmp_path, 3, "busy", kind="bg")
    live = load_bar.live_sessions(tmp_path, reader({1: Process("", "S", START)}))
    assert {pid: session.status for pid, session in live.items()} == {1: "busy"}


class FakeTab:
    def __init__(self, tab_id):
        self.tab_id = tab_id


class FakeSession:
    def __init__(self, tab):
        self.tab = tab


class FakeWindow:
    def __init__(self, window_id, tabs, current):
        self.window_id, self.tabs, self.current_tab = window_id, tabs, current


class FakeApp:
    """The few iterm2 App lookups `selected_tab` makes: `places` is {session id: (session or None, window or None)}."""

    def __init__(self, places):
        self.places, self.asked = places, []

    def get_session_by_id(self, session_id, include_buried=True):
        self.asked.append((session_id, include_buried))
        return self.places.get(session_id, (None, None))[0]

    def get_window_for_tab(self, tab_id):
        return next((window for _, window in self.places.values() if window and any(t.tab_id == tab_id for t in window.tabs)),
                    None)


def place(selected=True, session_id="pane-1"):
    """An app with one window of two tabs, `session_id` in the first; that tab is the window's selected one or not."""
    first, second = FakeTab("t1"), FakeTab("t2")
    window = FakeWindow("w1", [first, second], first if selected else second)
    return FakeApp({session_id: (FakeSession(first), window)})


def test_a_session_in_the_selected_tab_of_its_window_is_safe_to_ask_a_popover_for():
    app = place(selected=True)
    assert load_bar.selected_tab(app, "pane-1") == (True, "its tab t1 is the selected one of window w1")
    assert app.asked == [("pane-1", False)]  # a buried session is not looked for


@pytest.mark.parametrize("session, window, why", [
    (None, None, "no such session, or it is buried"),
    (FakeSession(None), None, "the session is in no tab"),
    (FakeSession(FakeTab("t1")), None, "its tab t1 is in no window"),
    (FakeSession(FakeTab("t1")), FakeWindow("w1", [FakeTab("t1")], None), "its window w1 has no selected tab"),
    (FakeSession(FakeTab("t1")), FakeWindow("w1", [FakeTab("t1"), FakeTab("t2")], FakeTab("t2")),
     "its tab t1 is not the selected one of window w1 (t2)")])
def test_any_doubt_about_where_the_session_is_is_a_no(session, window, why):
    assert load_bar.selected_tab(FakeApp({"pane-1": (session, window)}), "pane-1") == (False, why)


def click(monkeypatch, live, app=None, session_id="pane-1"):
    """Register the component and have iTerm2 call its click RPC on `app` (a selected tab by default); return what the
    popover was asked to show and the log."""
    import iterm2.statusbar

    monkeypatch.setattr(load_bar, "CLICK_POPOVER", True)  # the handler is off by default; these test it dormant
    opened, logged, app = [], [], app or place()

    async def open_popover(connection, identifier, session, html, size):
        opened.append((identifier, session, html, (size.width, size.height)))
        logged.append("(asked iTerm2)")  # the order against the click's own line

    async def get_app(connection):
        return app

    patch_rpc_call(monkeypatch, "async_open_status_bar_component_popover", open_popover, iterm2.statusbar)
    captured = Captured(monkeypatch)
    asyncio.run(load_bar.async_register(object(), logged.append, FakeMeter((1, 2, 0)), lambda: 100.0, live, lambda: NOW,
                                        get_app))
    captured.call(1, "c1", session_id=session_id)
    return opened, logged


def test_a_click_in_the_selected_tab_opens_the_popover_with_the_sessions_read_then_and_is_logged_first(monkeypatch):
    sessions = {1: held("busy", "/p/Proj", 125), 2: held("idle", "/p/Other", 3700, pid=2)}
    opened, logged = click(monkeypatch, lambda: sessions)
    [(identifier, session, page, size)] = opened
    assert (identifier, session) == ("todonauta.load", "pane-1")
    assert page == load_bar.popover_html(sessions, NOW)
    assert size == (load_bar.POPOVER_WIDTH, load_bar.popover_height(sessions))
    # logged before the request goes out: iTerm2 can die in it, and the log would hold no sign of the click
    assert logged == ["load: click on pane-1: popover asked for, its tab t1 is the selected one of window w1",
                      "(asked iTerm2)"]


def test_a_click_in_a_tab_that_is_not_selected_asks_for_no_popover_and_is_logged(monkeypatch):
    opened, logged = click(monkeypatch, lambda: {1: held("busy", "/p/Proj", 5)}, place(selected=False))
    assert opened == []
    assert logged == ["load: click on pane-1: no popover, its tab t1 is not the selected one of window w1 (t2)"]


def test_a_click_from_a_session_iterm2_does_not_list_asks_for_no_popover_and_is_logged(monkeypatch):
    opened, logged = click(monkeypatch, dict, place(), session_id="pane-9")
    assert opened == []
    assert logged == ["load: click on pane-9: no popover, no such session, or it is buried"]


def test_a_click_whose_app_lookup_fails_asks_for_no_popover_and_is_logged(monkeypatch):
    class Broken:
        def get_session_by_id(self, session_id, include_buried=True):
            raise RuntimeError("the app is gone")

    opened, logged = click(monkeypatch, dict, Broken())
    assert opened == []
    assert logged == ["load: the click on pane-1 failed: RuntimeError: the app is gone"]


def test_a_failed_click_is_logged_and_opens_nothing(monkeypatch):
    def broken():
        raise OSError("gone")

    opened, logged = click(monkeypatch, broken)
    assert opened == []
    assert logged == ["load: the click on pane-1 failed: OSError: gone"]


# ---- the module -------------------------------------------------------------------------------------------------


def test_importing_the_module_does_not_load_iterm2():
    done = subprocess.run([sys.executable, "-c", "import sys, todonauta.load_bar; print('iterm2' in sys.modules)"],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout == "False\n", done.stderr
