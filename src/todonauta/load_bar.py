"""The load status bar component: how many Claude Code sessions are working, over how many run (`●●●●○○○○○ 4/9`).

The FaustiMode watcher (`todonauta.fausti_watch`) registers it on each connection it holds, beside FaustiMode's switch,
so it lives while the watcher runs; with the watcher stopped, iTerm2 draws a 🐞 in its place. A status bar shows it
once the component is in the profile's layout (`layout_entry()`).

- **What it counts:** the interactive sessions in `~/.claude/sessions` whose claude runs, as FaustiMode counts them
  (`fausti_watch.read_sessions` and `running`: alive, not stopped, started when the file says); working is `busy`,
  FaustiMode's working block. `waiting` and `shell` are the user's move, and `bg` sessions (the spares Claude Code
  keeps warm) are not counted. The count is the Mac's, the same in every window.
- **The three cells:** `●` a working session, `◉` a `shell` one (idle with a command left running in the background:
  not working, but not free either) and `○` any other idle one, in that order. Only the `○` blink; `◉` stays. The
  look is the user's pick of six (2026-12-09, ADR-061's amendment): the glyphs are constants, no setting.
- **How it is read:** iTerm2 calls the component every `CADENCE` seconds for each bar that shows it; a count read in
  the last `FRESH` seconds is answered again, so all the windows cost one read. The processes are read through libproc,
  not `ps`: `ps` took 160 to 250 ms of CPU a call on this Mac.
- **The blink:** the idle cells (`○`) show for `BLINK` seconds, then are as long hidden (`HIDDEN`, as wide in the bar's
  Menlo, so nothing moves); iTerm2 has no blink of its own for a status bar. The frame is read off one clock, so every
  bar blinks in step, and a bar is called twice a frame, so a late call never skips one.
- **The click (off since 2026-12-13, `CLICK_POPOVER`):** iTerm2 3.7.10beta3 dies on a popover request for a pane whose
  view has no window, and its master does not check (ADR-061's amendment of 2026-12-13), so no click handler is
  registered until iTerm2 guards it: nothing of ours can ask iTerm2 for a popover. With the constant on, a click on the
  item opens a popover (`async_open_popover`, a page of HTML) that lists the running sessions by status, longest in it
  first, each with its project folder and how long it has been in that status (`popover_html`), but only when the
  clicked session is in its window's selected tab (`selected_tab`, read from a refreshed app right before the request;
  any doubt is a no). That narrows the race and does not close it: the tab can change after the check. Each click is
  logged, asked for or not and why, before the request goes out.
  It is read-only and holds no app handle: the click RPC (`__todonauta_load__on_click`) reads the session files afresh
  and answers one page, so it changes nothing in the saved layout entry (the entry is built from the registration
  request, which does not carry `onclick`). The bar's text is plain: iTerm2 3.7.9 draws the tags of a `Format.HTML`
  component as literal text (ADR-061's amendment of 2026-12-10), so the colours live in the popover only.

Stdlib only at import: the `iterm2` package loads when the component is registered or its layout entry is built.
"""

from __future__ import annotations

import base64
import ctypes
import html
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from todonauta import fausti_watch

IDENTIFIER = "todonauta.load"  # kept in every layout that holds the component: renaming it leaves a 🐞 there
FUNCTION = "claude_load_status_bar"  # the RPC's name; the saved layout entry holds it
SHORT = "Claude load"
DETAILED = "How many Claude Code sessions are working (busy), over how many run on this Mac."
EXEMPLAR = "●●●○○○○○ 3/8"
BLINK = 1.0  # seconds the idle cells show, then as long hidden
CADENCE = BLINK / 2  # seconds between two calls of a bar: two a frame of the blink
FRESH = 1.0  # seconds a count is answered again, so the bars of several windows share one read
LAYOUT_CLASS = "iTermStatusBarRPCProvidedTextComponent"
REGISTRATION_KEY = "registration request v2"
WORKING = "busy"
PARKED = "shell"  # a session file's status for an idle session that left a command running in the background
FILLED, EMPTY, BACKGROUND = "●", "○", "◉"  # a working session; an idle one (it blinks); one idle with a job running
HIDDEN = " "  # an idle cell in the blink's hidden frame: as wide as ○ in Menlo (all three are 1233 units in Menlo Bold)
CELLS = 12  # the most cells the bar takes: one a session up to here, scaled past it
CLICK_POPOVER = False  # register the click handler: off while iTerm2 shows a popover for a view with no window (ADR-061)

# The popover's sections, in order: a file's status, the bar's cell for it and the title. `waiting` and `idle` are both
# `○` in the bar (the user's move); the popover tells them apart.
POPOVER_STATUSES = (("busy", FILLED, "Working"), ("waiting", EMPTY, "Waiting for you"), ("idle", EMPTY, "Idle"),
                    ("shell", BACKGROUND, "Idle, command running"))
POPOVER_KINDS = {status for status, _, _ in POPOVER_STATUSES}
POPOVER_WIDTH, POPOVER_HEIGHTS = 340, (90, 520)  # points: the width, and the shortest and tallest the popover is
POPOVER_STYLE = (":root{color-scheme:light dark}body{font:13px -apple-system,system-ui;margin:8px 12px}"
                 "h4{margin:10px 0 3px;font-size:11px;text-transform:uppercase;letter-spacing:.04em}"
                 "h4 span{font-size:13px}.busy{color:#f5a623}.waiting{color:#4aa8ff}.idle{color:#3ecf6a}.shell{color:#2bb5a5}"
                 "table{width:100%;border-collapse:collapse}td{padding:2px 0}"
                 ".age{text-align:right;opacity:.6;font-variant-numeric:tabular-nums}.none{opacity:.6}")

PROC_PIDTBSDINFO = 3  # <sys/proc_info.h>: proc_pidinfo's flavor for a struct proc_bsdinfo
SSTOP = 4  # <sys/proc.h>: pbi_status of a stopped process (Ctrl+Z)


class _BsdInfo(ctypes.Structure):
    """struct proc_bsdinfo, <sys/proc_info.h> (136 bytes)."""

    _fields_ = [(name, ctypes.c_uint32) for name in (
        "pbi_flags", "pbi_status", "pbi_xstatus", "pbi_pid", "pbi_ppid", "pbi_uid", "pbi_gid", "pbi_ruid", "pbi_rgid",
        "pbi_svuid", "pbi_svgid", "rfu_1")] + [
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32)] + [
        (name, ctypes.c_uint32) for name in ("pbi_nfiles", "pbi_pgid", "pbi_pjobc", "e_tdev", "e_tpgid")] + [
        ("pbi_nice", ctypes.c_int32), ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64)]


def read_process(pid: int) -> fausti_watch.Process | None:
    """The process `pid` as `ps` would list it for `fausti_watch.running` (its state, `T` when stopped, and its start
    as `lstart` prints it in the C locale), or None when there is no such process.

    proc_pidinfo reads the kernel's record of a process of the same user, with no subprocess. psutil does this, but
    iTerm2's AutoLaunch Python, which runs the watcher, has only the iterm2 package, so it is these few lines of
    ctypes (as the tab counter's `phys_footprint`)."""
    info = _BsdInfo()
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    if libproc.proc_pidinfo(int(pid), PROC_PIDTBSDINFO, ctypes.c_uint64(0), ctypes.byref(info),
                            ctypes.sizeof(info)) != ctypes.sizeof(info):
        return None
    return fausti_watch.Process("", "T" if info.pbi_status == SSTOP else "S", time.ctime(info.pbi_start_tvsec))


def processes(pids: Iterable[int], read=read_process) -> dict[int, fausti_watch.Process]:
    """{pid: Process} of the pids that name a process."""
    return {pid: process for pid in pids if (process := read(pid)) is not None}


def live_sessions(sessions_dir: Path = fausti_watch.SESSIONS_DIR, read=read_process) -> dict[int, fausti_watch.Session]:
    """{pid: Session} of the interactive sessions whose claude runs, as FaustiMode counts them: the bar's count and
    the popover's rows come from this one read."""
    sessions = fausti_watch.read_sessions(sessions_dir)
    return fausti_watch.running(sessions, processes(sessions, read))


def load(sessions_dir: Path = fausti_watch.SESSIONS_DIR, read=read_process) -> tuple[int, int, int]:
    """(working, running, parked): the running sessions that are `busy`, all the running sessions, and those that are
    idle with a command left running in the background (`shell`)."""
    live = live_sessions(sessions_dir, read)
    return (sum(session.status == WORKING for session in live.values()), len(live),
            sum(session.status == PARKED for session in live.values()))


def idle_shown(now: float, blink: float = BLINK) -> bool:
    """Whether the idle cells show at `now` (seconds on any one clock): `blink` seconds shown, then as long hidden."""
    return int(now // blink) % 2 == 0


def scaled(part: int, whole: int, cells: int) -> int:
    """The cells that `part` of `whole` sessions take of `cells`: one each when they fit, else in proportion, never
    none while one exists nor all while one does not."""
    if whole <= cells:
        return part
    count = round(part * cells / whole)
    if part > 0:
        count = max(count, 1)
    if part < whole:
        count = min(count, cells - 1)
    return count


def gauge(working: int, total: int, idle: bool = True, parked: int = 0) -> str:
    """`●●●●◉◉○○○`: one cell a session, up to CELLS cells, filled for each working one, then a `◉` for each parked one
    (idle with a command running in the background), then the idle `○`. Past CELLS the bar is scaled to CELLS, working
    first, then the parked among the rest, each never empty while one exists nor taking every cell while another kind
    does (a last cell shared by parked and idle sessions shows idle). No session, no bar. With `idle` false the idle
    cells are HIDDEN, the blink's other frame, the same width; the parked cells stay."""
    cells = min(total, CELLS)
    filled = scaled(working, total, cells)
    held = scaled(parked, total - working, cells - filled)
    return FILLED * filled + BACKGROUND * held + (EMPTY if idle else HIDDEN) * (cells - filled - held)


def label(working: int, total: int, idle: bool = True, parked: int = 0) -> list[str]:
    """What the bar shows, longest first: iTerm2 draws the longest that fits. `idle` and `parked` as for `gauge`; the
    numbers never blink and say working over running, whatever the parked."""
    numbers = f"{working}/{total}"
    bar = gauge(working, total, idle, parked)
    return [f"{bar} {numbers}", numbers] if bar else [numbers]


class Meter:
    """The load, read again only when the last read is older than `fresh` seconds."""

    def __init__(self, read: Callable[[], tuple[int, int, int]] = load, fresh: float = FRESH, clock=time.monotonic):
        self.read, self.fresh, self.clock = read, fresh, clock
        self.last: tuple[float, tuple[int, int, int]] | None = None

    def value(self) -> tuple[int, int, int]:
        now = self.clock()
        if self.last is None or now - self.last[0] >= self.fresh:
            self.last = (now, self.read())
        return self.last[1]


def age(seconds: float) -> str:
    """How long as the popover words it: `42s`, `5m`, `1h 05m`, `2d 3h`; never negative (a clock a little behind)."""
    seconds = max(int(seconds), 0)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def folder(cwd: str | None) -> str:
    """The project folder of a session: the last part of its working directory (`?` when its file names none)."""
    return (Path(cwd).name or cwd) if cwd else "?"


def popover_rows(live: Mapping[int, fausti_watch.Session], now: float) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """[(status, glyph, [(folder, time in the status)])] for the statuses that have a session, in POPOVER_STATUSES
    order; in each, the longest in its status first. `now` is wall-clock seconds (the session files' own clock)."""
    rows = []
    for status, glyph, _ in POPOVER_STATUSES:
        held = sorted((session for session in live.values() if session.status == status), key=lambda s: s.board.since)
        if held:
            rows.append((status, glyph, [(folder(s.cwd), age(now - s.board.since / 1000)) for s in held]))
    return rows


def popover_html(live: Mapping[int, fausti_watch.Session], now: float) -> str:
    """The popover's page: the running sessions under their status, each as its project folder and how long it has been
    in that status. Read-only. Every text from a file is escaped; the colours follow the system's light or dark."""
    titles = {status: title for status, _, title in POPOVER_STATUSES}
    sections = []
    for status, glyph, items in popover_rows(live, now):
        lines = "".join(f'<tr><td>{html.escape(name)}</td><td class="age">{html.escape(since)}</td></tr>'
                        for name, since in items)
        sections.append(f'<h4 class="{status}"><span>{glyph}</span> {titles[status]} ({len(items)})</h4>'
                        f"<table>{lines}</table>")
    body = "".join(sections) or '<p class="none">No Claude Code session runs.</p>'
    return f"<!doctype html><meta charset=utf-8><style>{POPOVER_STYLE}</style>{body}"


def popover_height(live: Mapping[int, fausti_watch.Session]) -> int:
    """Points the popover needs for these sessions: a title and a row each, within POPOVER_HEIGHTS (it scrolls past)."""
    kinds = len({session.status for session in live.values() if session.status in POPOVER_KINDS})
    return min(max(POPOVER_HEIGHTS[0], 24 + 30 * kinds + 22 * len(live)), POPOVER_HEIGHTS[1])


def component():
    """The iterm2 StatusBarComponent: no knobs, called again every CADENCE seconds (the blink's pace)."""
    import iterm2

    return iterm2.StatusBarComponent(short_description=SHORT, detailed_description=DETAILED, knobs=[],
                                     exemplar=EXEMPLAR, update_cadence=CADENCE, identifier=IDENTIFIER)


def registration_request():
    """The RPCRegistrationRequest that `async_register` has the library send, built offline, as iTerm2 saves it in a
    layout entry (the library's async_subscribe_to_server_originated_rpc_notification, with no timeout)."""
    from iterm2 import api_pb2
    from iterm2.notifications import RPC_ROLE_STATUS_BAR_COMPONENT

    request = api_pb2.RPCRegistrationRequest()
    request.name = FUNCTION
    request.arguments.add().name = "knobs"
    request.role = RPC_ROLE_STATUS_BAR_COMPONENT
    component().set_fields_in_proto(request.status_bar_component_attributes)
    return request


def layout_entry(knobs=None) -> dict:
    """The component as an item of a profile's "Status Bar Layout" `components`, with these knob values."""
    data = registration_request().SerializeToString()
    return {"class": LAYOUT_CLASS, "configuration": {"knobs": dict(knobs or {}),
                                                      REGISTRATION_KEY: base64.b64encode(data).decode("ascii")}}


def selected_tab(app, session_id: str) -> tuple[bool, str]:
    """(asked_for_it_is_safe, why): whether the session `session_id` is in the selected tab of its window, as `app`
    (an iterm2 App, as fresh as the caller made it) has it, and in words why or why not, for the log.

    iTerm2 3.7.10beta3 raises, and dies, on a popover request for a pane whose view has no window, and a pane in a tab
    that is not its window's selected one has none (ADR-061's amendment of 2026-12-13). Any doubt about where the
    session is (not found, buried, in no tab or window, the window with no selected tab) is a no."""
    session = app.get_session_by_id(session_id, include_buried=False)
    if session is None:
        return False, "no such session, or it is buried"
    tab = session.tab
    if tab is None:
        return False, "the session is in no tab"
    window = app.get_window_for_tab(tab.tab_id)
    if window is None:
        return False, f"its tab {tab.tab_id} is in no window"
    current = window.current_tab
    if current is None:
        return False, f"its window {window.window_id} has no selected tab"
    if current.tab_id != tab.tab_id:
        return False, f"its tab {tab.tab_id} is not the selected one of window {window.window_id} ({current.tab_id})"
    return True, f"its tab {tab.tab_id} is the selected one of window {window.window_id}"


async def async_register(connection, log=print, meter=None, clock=time.monotonic, live=live_sessions,
                         wall=time.time, get_app=None) -> None:
    """Register the component on `connection`. The registration ends with the connection, so a watcher registers
    again on each one it opens. A read that fails shows `Load ?` and is logged once while it fails the same way.
    `meter` is anything with a `value()` like Meter's (a new Meter by default); `clock` sets the blink's frame. With
    `CLICK_POPOVER` on, a click opens a popover under the item with the running sessions (`popover_html`), read when it
    opens, from `live()` and `wall()` (the time of day), but only if the clicked session is in its window's selected
    tab (`selected_tab`, on the app `get_app(connection)` returns: `iterm2.async_get_app` by default, which refreshes
    the app's tabs and focus first). Every click is logged, the popover asked for or not and why, before the request is
    sent, since iTerm2 can die in it and then nothing could say a click came. A click that fails is logged. With
    `CLICK_POPOVER` off (the default) no click handler is registered."""
    import iterm2

    meter = meter or Meter()
    get_app = get_app or iterm2.async_get_app
    failed = []
    bar = component()

    async def claude_load_status_bar(knobs):
        try:
            working, total, parked = meter.value()
            value = label(working, total, idle_shown(clock()), parked)
        except Exception as error:  # iTerm2 only notes a failed call in its script history: say it here
            text = f"load: reading the sessions failed: {type(error).__name__}: {error}"
            if failed != [text]:
                log(text)
            failed[:] = [text]
            return ["Load ?", "?"]
        failed.clear()
        return value

    async def on_click(session_id):
        try:
            sessions = live()
            page, size = popover_html(sessions, wall()), iterm2.Size(POPOVER_WIDTH, popover_height(sessions))
            selected, why = selected_tab(await get_app(connection), session_id)  # last before the request: no work between
            log(f"load: click on {session_id}: {'popover asked for' if selected else 'no popover'}, {why}")
            if selected:
                await bar.async_open_popover(session_id, page, size)
        except Exception as error:  # iTerm2 only notes a failed click in its script history: say it here
            log(f"load: the click on {session_id} failed: {type(error).__name__}: {error}")

    await bar.async_register(connection, iterm2.StatusBarRPC(claude_load_status_bar),
                             onclick=on_click if CLICK_POPOVER else None)
