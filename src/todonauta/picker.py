"""The picker and the project commands: bare `tn`, `tn ls`, `tn new`, `tn open` and `-w` (ADR-010).

Loaded only on their path, never by `tn todo`: click is imported here and nowhere else in the command.

    tn                  fuzzy-pick a project (fzf) to open, or `+ New project` to make one
    tn ls               table of the projects: git status, CLAUDE.md, created, last touched, size (alias: list)
    tn new NAME         scaffold a project folder: a starter CLAUDE.md and `git init` (and, with `new_tab_color = true` in
                        config.toml, an `.envrc` with a tab colour no other project has)
    tn open NAME       open the project's TODO.md in $EDITOR; the shell stays in the project

-w/--where before the command says where the picker opens, and `tn open -w` where `open` does (`tn -w split open X` works too; the
option after `open` wins when both are given): `same` (the default, this shell),
`split` (a split pane of the current iTerm2 window) or `window` (a new iTerm2 window); a prefix works (`-w s`, `-w w`). Both
other places need the `iterm2` extra and type `tn open NAME` into the new pane.

`tn ls` sorts with -s name|touched|created|size|git (a prefix works) and -r reverses. With no -s it is `-s touched -r`: the
project touched last sits right above the prompt. Dates and sizes start with the newest or biggest, names A-Z (capitals first,
as the picker lists them), git with dirty first; ties keep name order. CREATED is the folder's birth time (macOS; the mtime
elsewhere), LAST TOUCHED the newest file outside `.git`, SIZE the disk usage, close to `du -sh` (allocated blocks; a hard link
counts every time). It is the one command that walks every file.

The picker lists one project a line with what helps to choose: DOING, BLOCKED and OPEN task counts of the live list (read with
`tn todo`'s own parser; a dot is zero or no TODO.md; `+2` after OPEN is two files waiting in todo.d/), DONE/WK
(the tasks that turned [x] since this week's Monday: the list now against the last commit before Monday, so it needs git and a
committed TODO.md; the Monday side is cached per project and week in $XDG_CACHE_HOME/todonauta/done-baseline/), ACTIVITY (a
glyph a week for 16 weeks, taller for more days with a commit or a Claude Code session), LAST (the newest commit or session, or
TODO.md's mtime without either) and GIT (`3 dirty` changed files, `↑2` commits the upstream lacks, `no git`; blank when clean
and pushed). Typing matches the name only, best match first. Right and Left sort by the next or the previous column, Tab and
Shift-Tab reverse the one in use, each column keeps its direction, and the choice is saved in
$XDG_CONFIG_HOME/todonauta/picker.json for the next `tn`. The preview pane shows the CLAUDE.md purpose, the branch, the head
of the task list, a heat map of the last weeks and the latest commits. Session times come from ~/.claude/projects/, the only
signal for a project with no git history. NO_COLOR or PTODO_COLOR=off turns the colour off.

A project may have aliases, `aliases: TN, tn2` in the front matter of its TODO.md: `tn open TN` opens it, a folder name always
beats an alias, an alias two projects claim opens neither, and `tn new` refuses a name that is an alias. The picker lists no
aliases.

Opening a project in this shell is the job of the function `tn shell zsh` prints: a child process cannot cd its parent. The
function runs the command with TN_CD_FILE set, the command leaves the project's path there (after `tn todo init` when the
project has no TODO.md), and the function cds into it and runs the editor on TODO.md, then the Claude Code hand-off loop.
Without the function the command runs $EDITOR itself, in the project's folder.

fzf runs the preview and the reloads through `$SHELL -c`, where the function does not exist, so they call the interpreter that
runs this (`python -m todonauta preview NAME`, `picker-list`): hidden commands, not for typing.
"""

import asyncio
import colorsys
import functools
import json
import math
import multiprocessing
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import click
from click.shell_completion import CompletionItem

from todonauta.delegate import settings

_SETTINGS = settings()
PROJECTS_DIR = _SETTINGS["projects_dir"]  # `projects_dir` in config.toml (ADR-063)
NEW_TAB_COLOR = _SETTINGS["new_tab_color"]  # `new_tab_color` in config.toml: `tn new` writes an `.envrc` with a tab colour (ADR-060)
NEW_PROJECT_SENTINEL = "+ New project"
# This command as another process runs it: fzf's preview and reloads, `tn todo init`. The interpreter that runs this, not a `tn`
# on the PATH: `python -m todonauta` and a tool venv work alike, and fzf's `$SHELL -c` has no `tn` function.
TN = (sys.executable, "-m", "todonauta")
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"  # one folder of session logs (*.jsonl) per working directory
BAR_WEEKS = 16  # weeks in the one-line activity bar of a picker row
HEAT_WEEKS = 26  # weeks in the preview's day-by-day heat map (fewer when the preview pane is narrow)
RECENT_COMMITS = 5
SCAN_PROCESSES = min(os.cpu_count() or 4, 16)  # forked processes that walk the projects' files for `tn ls` (see _scan_many)
SCAN_BATCH = 1000  # files one walk job `lstat`s; a folder with more is split (a big project can hold folders of 48k files)
# The picker's saved order (ADR-008): one small file, so a Tab in one terminal is still there in the next.
PICKER_PREFS = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "todonauta" / "picker.json"
# DONE/WK's Monday side, one small file per project and week (ADR-045): a cache, so not in the config folder.
BASELINE_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "todonauta" / "done-baseline"

CLAUDE_MD_TEMPLATE = """\
# {name}

## Purpose

## Layout

## Ground rules
"""

# A new project's tab colour, only with `new_tab_color = true` in config.toml (ADR-060). `.envrc` sets `iterm_tab_color` (a name
# or three numbers) and the user's shell hook paints the tab with it; without that hook the file means nothing, hence the switch.
# The names are the ones such a hook commonly paints, so a project that sets one counts as that colour.
TAB_COLOR_NAMES = {
    "red": (200, 0, 0),
    "green": (0, 140, 0),
    "blue": (30, 90, 200),
    "orange": (220, 120, 0),
    "yellow": (200, 180, 0),
    "purple": (130, 60, 190),
    "grey": (120, 120, 120),
    "gray": (120, 120, 120),
}
# Colours a shell paints for a state, which a project must not look like: a failed command (shown inside a coloured project
# too), the home folder's own `.envrc`, and a running command and vim outside a project (iTerm2 takes 255, not 256).
SHELL_TAB_COLORS = ((120, 0, 0), (200, 0, 0), (0, 0, 255), (0, 40, 40))
_TAB_COLOR_LINE = re.compile(r"""^\s*(?:export\s+)?iterm_tab_color=(["']?)([^"'#\n]*)\1\s*(?:#.*)?$""", re.M)


def _tab_colors_in_use() -> list[tuple[int, int, int]]:
    """The `iterm_tab_color` of each project's `.envrc` and of its sub-folders', a name as its R G B.

    A file that cannot be read and a value that is neither a known name nor three numbers are skipped.
    """
    colors = []
    for envrc in sorted([*PROJECTS_DIR.glob("*/.envrc"), *PROJECTS_DIR.glob("*/*/.envrc")]):
        try:
            text = envrc.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for _, value in _TAB_COLOR_LINE.findall(text):
            value = value.strip().lower()
            if value in TAB_COLOR_NAMES:
                colors.append(TAB_COLOR_NAMES[value])
            elif re.fullmatch(r"\d{1,3} +\d{1,3} +\d{1,3}", value):
                colors.append(tuple(min(int(n), 255) for n in value.split()))
    return colors


def _color_distance(a, b) -> float:
    """How far apart two R G B colours look: the "redmean" weighting of compuphase.com/cmetric.htm (a few lines, no library)."""
    mean_red = (a[0] + b[0]) / 2
    dr, dg, db = (x - y for x, y in zip(a, b))
    return math.sqrt((2 + mean_red / 256) * dr * dr + 4 * dg * dg + (2 + (255 - mean_red) / 256) * db * db)


def _tab_color_candidates():
    """A hue wheel of clear, mid-to-bright colours: grey and near-black read as a tab with no colour, near-white hides its title."""
    for hue in range(0, 360, 5):
        for saturation in (0.45, 0.7, 0.95):
            for value in (0.55, 0.75, 0.95):
                yield tuple(round(c * 255) for c in colorsys.hsv_to_rgb(hue / 360, saturation, value))


def _new_tab_color() -> tuple[int, ...]:
    """The candidate farthest from every colour in use and from the shell's own (the first one on a tie)."""
    used = [*SHELL_TAB_COLORS, *_tab_colors_in_use()]
    return max(_tab_color_candidates(), key=lambda c: min(_color_distance(c, u) for u in used))


class Git(NamedTuple):
    """What the picker's GIT cell says about a project's repository."""

    kind: str  # "clean", "dirty", "no git" or "git error"
    changed: int = 0  # entries `git status` lists: modified, staged and untracked (a new folder is one entry)
    ahead: int = 0  # commits the branch has and its upstream has not; 0 with no upstream (nothing to push to)


def _run_git(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Every git the picker runs goes through here, with GIT_OPTIONAL_LOCKS=0 in its environment only (not the editor's).

    A plain `git status` takes `.git/index.lock` to write back the stat data it refreshed. fzf kills a stale reload or preview
    with SIGKILL, and a Ctrl-C can land before git installs its cleanup handler, so the empty lock stayed and blocked every
    later `git add` there. Without optional locks git reads the index and never takes the lock: the answer is the same.
    """
    return subprocess.run(cmd, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, **kwargs)


def _git(path: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """`git -C path args` through `_run_git`."""
    return _run_git(["git", "-C", str(path), *args], **kwargs)


def _status_lines(path: Path) -> list[str] | None:
    """`git status -b` as lines, the `## main...origin/main [ahead 1]` header first; None when git fails.

    The header is always there, so a clean repository has one line, not none.
    """
    result = _git(path, "status", "--porcelain=v1", "-b", capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode == 0 and result.stdout else None


def _git_state(path: Path) -> Git:
    """One `git status` for the picker: how many entries changed and how many commits are unpushed.

    Only `ahead` is read from the header: it is exact without a fetch, while `behind` is as old as the last one.
    """
    if not (path / ".git").exists():
        return Git("no git")
    lines = _status_lines(path)
    if lines is None:
        return Git("git error")
    head, *changed = lines
    ahead = re.search(r"\[[^\]]*\bahead (\d+)", head)  # `[` cannot be in a branch name, so this is the tracking part
    return Git("dirty" if changed else "clean", len(changed), int(ahead.group(1)) if ahead else 0)


def _git_status(path: Path) -> str:
    return _git_state(path).kind


def _scan(path: Path) -> tuple[float, int]:
    """One walk of the project: (newest file mtime, bytes on disk).

    The mtime ignores `.git` (a commit or a fetch is not touching the project); the size
    counts it. The size is disk usage, close to `du` (allocated blocks, so a tree of many small
    files weighs what it costs), not the sum of file lengths; unlike `du` it counts a hard
    link every time and adds no directory blocks. Symlinks count as themselves,
    not as their targets, and unreadable entries are skipped, so one bad file cannot sink
    the whole listing. The walk is `_scan_many`'s, in forked processes.
    """
    return _scan_many([path])[0]


def _scan_dir(job: tuple[int, str, bool, list[str] | None]) -> tuple[int, list, float | None, int]:
    """One job of the walk: list a folder (`names` None) or `lstat` a batch of its files.

    Returns (project index, the jobs that follow, newest mtime outside .git or None, bytes on disk). Listing classifies
    the entries as `os.walk` does, so what is counted is what the serial walk counted: a symlink to a folder is neither
    entered nor counted, a symlink to a file counts as itself, and an unreadable folder or file is skipped. A folder with
    more than SCAN_BATCH files hands them on as batches instead of `lstat`-ing them itself.
    """
    i, top, in_git, names = job
    below = []
    if names is None:
        try:
            with os.scandir(top) as it:
                entries = list(it)
        except OSError:
            return i, [], None, 0
        names = []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                names.append(entry.name)
                continue
            try:
                linked = entry.is_symlink()
            except OSError:
                linked = False
            if not linked:
                below.append((i, entry.path, in_git or entry.name == ".git", None))
        if len(names) > SCAN_BATCH:
            below += [(i, top, in_git, names[k : k + SCAN_BATCH]) for k in range(0, len(names), SCAN_BATCH)]
            names = []
    newest, size = None, 0
    for name in names:
        try:
            st = os.lstat(os.path.join(top, name))
        except OSError:
            continue
        size += st.st_blocks * 512
        if not in_git:
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
    return i, below, newest, size


def _scan_many(paths: list[Path]) -> list[tuple[float, int]]:
    """`_scan` of each path, all the walks sharing one pool of forked processes.

    The walk goes a level of folders at a time (a job is a folder to list or a batch of files to `lstat`, see `_scan_dir`).
    Processes, not threads: it is one `lstat` per file (a big project has 250k) and every one gives the GIL up and takes it back,
    so threads were slower than one (124k warm files: 1.9 s serial, 3.9 s with 4 threads, 0.7 s with 16 processes). The pool
    forks here, so call this before starting threads. The pool pickles `_scan_dir` by its module's name. The workers ignore
    Ctrl-C (the terminal sends it to all of them, and each printed its own KeyboardInterrupt): the parent's ends the pool,
    which kills them, and click prints "Aborted!".
    """
    newest: list[float | None] = [None] * len(paths)
    size = [0] * len(paths)
    level = [(i, str(path), False, None) for i, path in enumerate(paths)]
    ignore_ctrl_c = (signal.SIGINT, signal.SIG_IGN)
    with multiprocessing.get_context("fork").Pool(SCAN_PROCESSES, signal.signal, ignore_ctrl_c) as pool:
        while level:
            below = []
            for i, jobs, mtime, blocks in pool.imap_unordered(_scan_dir, level, max(1, len(level) // (SCAN_PROCESSES * 16))):
                below += jobs
                size[i] += blocks
                if mtime is not None:
                    newest[i] = mtime if newest[i] is None else max(newest[i], mtime)
            level = below
    return [(path.stat().st_mtime if n is None else n, s) for path, n, s in zip(paths, newest, size)]


def _created(path: Path) -> float:
    """When the project folder was made (macOS birth time; mtime elsewhere)."""
    st = path.stat()
    return getattr(st, "st_birthtime", st.st_mtime)


def _human_size(n: float) -> str:
    """4.2K, 380M, 1.5G (a few lines, so no `humanize` dependency for it)."""
    for unit in ("B", "K", "M", "G"):
        if n < 1000 or unit == "G":
            break
        n /= 1024
    return f"{n:.0f}{unit}" if unit == "B" or n >= 10 else f"{n:.1f}{unit}"


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _project_names() -> list[str]:
    return sorted(p.name for p in PROJECTS_DIR.iterdir() if p.is_dir())


def _complete_project_name(ctx, param, incomplete):
    """Tab completion for a project name (`tn open <tab>`): case-insensitive prefix.

    zsh needs the matches added with a case-insensitive `compadd -M` matcher instead of Click's stock `compadd -U` (no zsh-side
    matching), which would paste `TOMLConfig` after the typed `t` (`tTOMLConfig`) instead of replacing it.
    """
    prefix = incomplete.lower()
    return [CompletionItem(n) for n in _project_names() if n.lower().startswith(prefix)]


def _complete_where(ctx, param, incomplete):
    return [CompletionItem(v) for v in _WHERE_VALUES if v.startswith(incomplete.lower())]


def _alias_scan():
    """The delegate module's `scan_projects` over the folders `tn` lists: (routes, clashes) of folder names and `aliases:` (ADR-012).

    Only PROJECTS_DIR, the folders `tn` lists, whatever roots the delegate module may have: a caller can hand any typed name to
    `tn open`. An alias is only ever a key into `routes`; the folder that comes back is one the scan found, so no typed text
    becomes part of a path.
    """
    return _s_todo().load_t_delegate().scan_projects([PROJECTS_DIR])


def _project_dir(name: str) -> Path:
    # macOS paths are case-insensitive: `tn open aurelian` must land in `Aurelian`, not in a
    # lowercase alias of it (its pane's cwd, TODO hooks and project name would all differ).
    name = next((n for n in _project_names() if n.lower() == name.lower()), name)
    path = PROJECTS_DIR / name
    if path.is_dir():
        return path
    # Not a folder: maybe an alias of one (`aliases: TN` in TodoNauta's TODO.md). A folder name always wins, so this runs only
    # when none matches; an alias that two projects claim opens neither (the exit status lets a caller fall back to the picker).
    routes, clashes = _alias_scan()
    key = name.casefold()
    if key in clashes:
        click.echo(f"The alias {name} is claimed by {' and '.join(clashes[key])}: open one of them by its name.", err=True)
        sys.exit(1)
    if key in routes:
        return routes[key]
    candidates = [p.name for p in PROJECTS_DIR.iterdir() if p.is_dir() and name.lower() in p.name.lower()]
    hint = f" Did you mean: {', '.join(candidates)}?" if candidates else ""
    click.echo(f"No such project: {name}.{hint}", err=True)
    sys.exit(1)


def _scaffold(name: str) -> Path:
    path = PROJECTS_DIR / name
    if path.exists():
        click.echo(f"Project already exists: {path}", err=True)
        sys.exit(1)
    routes, clashes = _alias_scan()  # no folder has this name, so a match is an alias, which a new folder would silently take over
    owners = clashes.get(name.casefold()) or ([routes[name.casefold()].name] if name.casefold() in routes else [])
    if owners:
        click.echo(f"{name} is an alias in the front matter of {' and '.join(owners)}: a folder with that name would take it over.", err=True)
        sys.exit(1)
    color = _new_tab_color() if NEW_TAB_COLOR else None  # read before the folder exists, so it is not counted
    path.mkdir(parents=True)
    (path / "CLAUDE.md").write_text(CLAUDE_MD_TEMPLATE.format(name=name))
    if color:
        # Not approved in direnv's or autoenv's list: approving code that runs in the user's shells is the user's step, so
        # the first `cd` into the project asks.
        (path / ".envrc").write_text(f'export iterm_tab_color="{" ".join(map(str, color))}"\n')
    _run_git(["git", "init", "-q", str(path)], check=True)
    return path


def _ensure_todo(path: Path):
    """A project opens on its task list; create TODO.md (`tn todo init`) when it has none."""
    if not (path / "TODO.md").exists():
        subprocess.run([*TN, "todo", "init"], cwd=path, check=True)


def _run_here(path: Path):
    """Open the project in the current shell: hand the path to the `tn` shell function, which
    does the cd and runs the editor (see the module docstring); without it, run the editor here."""
    _ensure_todo(path)
    cd_file = os.environ.get("TN_CD_FILE")
    if cd_file:
        Path(cd_file).write_text(str(path))
    else:
        subprocess.run([os.environ.get("EDITOR", "nvim"), "TODO.md"], cwd=path)


def _open_pane(path: Path, split: bool = False):
    from todonauta.fausti import CLOSE_TIMEOUT, INSTALL_HINT

    try:
        import iterm2
    except ImportError:
        raise click.ClickException(f"-w split and -w window need the iterm2 package: {INSTALL_HINT}") from None

    async def _open(connection):
        websocket = getattr(connection, "websocket", None)  # iTerm2 never answers the close frame; the default wait is 10 s
        if websocket is not None and hasattr(websocket, "close_timeout"):
            websocket.close_timeout = CLOSE_TIMEOUT
        app = await iterm2.async_get_app(connection)
        if split:
            current = app.current_terminal_window.current_tab.current_session
            target = await current.async_split_pane(vertical=False)
        else:
            window = await iterm2.Window.async_create(connection)
            target = window.current_tab.current_session
        # A fresh pane/window's shell hasn't finished sourcing its rc files
        # yet -- sending text immediately can race a not-yet-defined shell
        # function (e.g. iTerm2 shell integration) and print a "command not
        # found".
        await asyncio.sleep(1)
        await target.async_send_text(f"tn open {shlex.quote(path.name)}\n")
        if split:
            await target.async_activate()

    asyncio.set_event_loop(asyncio.new_event_loop())  # iterm2 asks for the current loop, which 3.14 no longer makes
    iterm2.run_until_complete(_open)


def _open_project(path: Path, where: str):
    if where == "same":
        _run_here(path)
    else:
        _open_pane(path, split=(where == "split"))


# ---------------------------------------------------------------- the picker's data
#
# Everything here is cheap on purpose (a TODO.md parse, `git log`, a listdir of the session logs): the picker
# opens at once, so it never uses _scan(), which walks every file (a big project has 250k) and takes seconds.


def _s_todo():
    """The list's module, `tn todo`'s code, imported when the picker first needs it.

    Its `parse` knows what the live list is (not the dated snapshots below it, which hold copies of finished and
    in-progress tasks), so the picker counts what `tn todo head` says instead of a grep that would count twice.
    """
    from todonauta import todo

    return todo


class Counts(NamedTuple):
    doing: int
    blocked: int
    todo: int
    waiting: int = 0  # files in todo.d/ that no command has merged into the list yet: what the preview calls "+ N waiting"
    done_week: int | None = None  # tasks finished since this week's Monday; None when git cannot say (see _done_this_week)


def _git_text(path: Path, *args: str) -> str | None:
    """What `git -C path args` prints; None when git fails or is not installed. Bytes that are not UTF-8 become U+FFFD."""
    try:
        result = _git(path, *args, capture_output=True, text=True, errors="replace")
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def _finished_texts(s, lines: list[str]) -> Counter:
    """The text of every [x] task in a list, the dated sections below it included: `archive` moves a finished task down there.

    A Counter, not a set: a task worded the same that is finished again (a weekly one) is one more.
    """
    return Counter(t.text for t in s.parse(lines, live=False) if t.status == "x")


def _baseline_file(path: Path) -> Path:
    """Where a project's cached baseline lives: its path with every non-alphanumeric as `-`, the way `_session_dir` names a folder."""
    return BASELINE_CACHE / f"{re.sub(r'[^A-Za-z0-9]', '-', str(path))}.json"


def _read_baseline(path: Path, week: date) -> Counter | None:
    """The cached baseline of `week` (its Monday) for this project, or None: no file, another week, another path, or a file that
    is not ours (a cache never stops the picker, so anything odd is a miss and the lookup runs)."""
    try:
        data = json.loads(_baseline_file(path).read_text(encoding="utf-8"))
        done = data["done"]
        if data["path"] != str(path) or data["monday"] != week.isoformat() or not isinstance(done, dict):
            return None
        if not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in done.values()):
            return None
        return Counter(done)
    except (OSError, ValueError, KeyError, TypeError):  # missing, unreadable, not JSON, not an object, a key short
        return None


def _write_baseline(path: Path, week: date, rev: str, before: Counter) -> None:
    """Keep the baseline through a temp file and a rename (fzf kills a reload that a second key press makes stale, and a plain write
    killed half-way would leave a truncated file); each project has its own file, so the threads of `_gather_all` never share one.
    The next week overwrites it, so nothing is pruned. `rev` is only a breadcrumb for whoever opens the file."""
    file = _baseline_file(path)
    temp = file.with_name(f"{file.name}.{os.getpid()}.tmp")
    text = json.dumps({"path": str(path), "monday": week.isoformat(), "rev": rev, "done": dict(before)}) + "\n"
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, file)
    except OSError:  # read-only home, full disk, a file where the folder should be: the next reload just looks it up again
        try:
            temp.unlink()  # whatever the failure left; this can fail too (no folder, no right), and a cache must not stop the picker
        except OSError:
            pass


def _monday_baseline(path: Path, week: date) -> Counter | None:
    """The [x] tasks TODO.md held at the last commit before `week`'s Monday 00:00; None when git cannot tell (see `_done_this_week`).

    A baseline read from a commit cannot change once Monday has passed, so it is cached per project and week and a reload skips both
    lookups. Nothing else is: not "unknown" and not the empty baseline of a list first committed this week, which depend on what git
    tracks now (a `git add TODO.md` on Wednesday must turn the dot into a number) and are cheap, since the history they walk is
    this week's. Known gap: a rebase, a reset or a pull of commits dated before Monday that changes which commit that is keeps the old
    baseline until next Monday (delete BASELINE_CACHE to drop it); checking HEAD would bring the git call back.
    """
    cached = _read_baseline(path, week)
    if cached is not None:
        return cached
    monday = int(datetime.combine(week, datetime.min.time()).timestamp())
    rev = _git_text(path, "rev-list", "-1", f"--before={monday}", "HEAD")
    if rev is None:  # git failed: no commit yet, or not a repository after all
        return None
    rev = rev.strip()
    old = _git_text(path, "show", f"{rev}:./TODO.md") if rev else None  # fails when TODO.md was not in that commit
    if old is None:  # never committed or ignored is not a list that began this week: unknown
        return Counter() if _git_text(path, "ls-files", "--error-unmatch", "--", "TODO.md") is not None else None
    before = _finished_texts(_s_todo(), _s_todo().split_lines(old))
    _write_baseline(path, week, rev, before)
    return before


def _done_this_week(path: Path, now: float, finished: Counter) -> int | None:
    """How many tasks turned [x] since this week's Monday 00:00 (the week the activity bar ends in); None when git cannot tell.

    A `[x]` line has no date, so the answer is a difference: the [x] tasks the list has now (`finished`, from the working tree, so
    what is not committed yet counts) minus those in TODO.md as of Monday (the last commit before it, `_monday_baseline`). `archive`
    moving a task below the list changes nothing (both sides read the dated sections too). The baseline is two git lookups the first
    time in a week (`rev-list -1` stops at the first commit before Monday; a path-limited `git log` would walk the whole history of a
    list that has none) and a small file after that.

    Known gaps: `prune` deletes a task outright, so one finished and pruned within the week is not counted; and a list first
    committed after Monday has an empty baseline, so it counts every [x] it holds (a copy of an older list would count its past).
    No repository, no commit, or a TODO.md git does not track (nothing to compare with: every [x] would count) is None.
    """
    if not (path / ".git").exists():
        return None
    before = _monday_baseline(path, _monday(datetime.fromtimestamp(now).date()))
    return None if before is None else sum((finished - before).values())


def _task_counts(path: Path, now: float | None = None) -> Counts | None:
    """In progress, blocked and open tasks of the project's live list, the files waiting in todo.d/ and the tasks done this week;
    None with no TODO.md or an unreadable one.

    A decoration must not stop the picker, so any failure (a TODO.md with invalid UTF-8 makes the list's code raise
    NotUTF8, a TodoError) just blanks the cells.
    """
    todo = path / "TODO.md"
    if not todo.exists():
        return None
    try:
        s = _s_todo()
        lines = s.read_lines(todo)
        found = Counter(t.status for t in s.parse(lines))
        done = _done_this_week(path, time.time() if now is None else now, _finished_texts(s, lines))
        return Counts(found["-"], found[s.BLOCKED], found[" "], len(s.inbox_files(todo)), done)
    except Exception:
        return None


def _commit_times(path: Path) -> list[float]:
    """Author time of every commit on HEAD, newest first; [] without a repository or a commit.

    Sorted here: `git log` follows the parent chain, so a rebased or imported history is not in date order.
    """
    if not (path / ".git").exists():
        return []
    result = _git(path, "log", "--format=%at", capture_output=True, text=True)
    return sorted((float(t) for t in result.stdout.split()), reverse=True) if result.returncode == 0 else []


def _session_dir(path: Path) -> Path:
    """Where Claude Code keeps the sessions run in `path`: the folder's path with every non-alphanumeric as `-`."""
    return CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _session_times(path: Path) -> list[float]:
    """When each Claude session of the project last wrote: the *.jsonl logs directly in its session folder.

    Sessions run in a subfolder or a scratchpad have a folder of their own and do not count. This is the
    activity of the projects that have no commits.
    """
    times = []
    try:
        for log in _session_dir(path).glob("*.jsonl"):
            try:
                times.append(log.stat().st_mtime)
            except OSError:
                pass  # deleted meanwhile
    except OSError:
        pass
    return times


class Row(NamedTuple):
    name: str
    counts: Counts | None
    git: Git
    times: tuple[float, ...]  # every commit and Claude session, newest first
    last: float | None  # the newest of those and TODO.md's own mtime: the one thing a project without either has


def _gather(path: Path, now: float | None = None) -> Row:
    times = tuple(sorted(_commit_times(path) + _session_times(path), reverse=True))
    stamps = list(times[:1])
    try:
        stamps.append((path / "TODO.md").stat().st_mtime)
    except OSError:
        pass
    return Row(path.name, _task_counts(path, now), _git_state(path), times, max(stamps, default=None))


def _gather_all(paths: list[Path], now: float | None = None) -> list[Row]:
    """One row per project, in order; the work is waiting on git, so threads make all the projects as slow as the slowest."""
    with ThreadPoolExecutor() as pool:
        return list(pool.map(functools.partial(_gather, now=now), paths))


# ---------------------------------------------------------------- the picker's order
#
# One sort per column, named after it. Right moves to the next one and Left to the previous, wrapping round; Tab reverses the
# one in use. The key and the direction of each key are saved, so the picker opens the way it was left. The order of this dict
# is the order of the cycle and the order of the columns on screen, so Right moves the bold title one column to the right: A-Z
# first (the order before there was a choice), the other columns after it. ADR-008 (Tab cycled the keys, in an order
# of its own) and ADR-040 (Right and Left do, in the order of the columns; Tab reverses).

PICKER_SORTS = {  # each key's own direction, the one it opens in
    "name": "name, A-Z",
    "doing": "most tasks in progress",
    "blocked": "most blocked tasks",
    "open": "most open tasks",
    "done": "most tasks done this week",
    "activity": "most active days in 16 weeks",
    "last": "last activity, newest first",
    "git": "most changes to commit or push",
}
PICKER_SORTS_REVERSED = {  # the same keys, reversed with Tab
    "name": "name, Z-A",
    "doing": "fewest tasks in progress",
    "blocked": "fewest blocked tasks",
    "open": "fewest open tasks",
    "done": "fewest tasks done this week",
    "activity": "fewest active days in 16 weeks",
    "last": "last activity, oldest first",
    "git": "fewest changes to commit or push",
}
DEFAULT_PICKER_SORT = "name"


def _git_rank(git: Git) -> tuple[int, int, int]:
    """Needs attention first, as `tn ls -s git`: changed files, then unpushed commits; then a broken repository, no repository, clean."""
    if git.changed or git.ahead:
        return 0, -git.changed, -git.ahead
    return {"git error": 1, "no git": 2}.get(git.kind, 3), 0, 0


def _sort_rows(rows: list[Row], key: str, now: float, reverse: bool = False) -> list[Row]:
    """The rows in the picker order `key`: the best first, those with nothing to rank (no TODO.md, no activity) after the rest.

    Ties go A-Z, whatever order the rows came in. "activity" is the number of days the bar draws (the sum of its glyph heights),
    not commits, so the order is what is on screen. `reverse` turns the ranking round (Z-A, oldest first, fewest first) and
    nothing else: what cannot be ranked still goes last and ties still go A-Z, as `tn ls -r` keeps its ties in name order.
    "activity" and "git" rank every row, so there is no last part to keep for them: reversed, git puts a clean tree first.
    """
    today = datetime.fromtimestamp(now).date()

    def count(value):  # value(counts) -> the number the column shows; no list, or a count that is None (unknown), cannot be ranked
        def rank(r):
            n = value(r.counts) if r.counts else None
            return None if n is None else -n

        return rank

    ranks = {  # the rank each key sorts up by, best first; None is a row with nothing to rank
        "name": lambda r: r.name,
        "last": lambda r: None if r.last is None else -r.last,
        "activity": lambda r: -sum(_week_heights(_day_counts(r.times), today, BAR_WEEKS)),
        "doing": count(lambda c: c.doing),
        "blocked": count(lambda c: c.blocked),
        "open": count(lambda c: c.todo + c.waiting),  # what the cell says: `10 +9` is 19, the files waiting are open tasks
        "done": count(lambda c: c.done_week),
        "git": lambda r: _git_rank(r.git),
    }
    scored = [(ranks[key](r), r) for r in sorted(rows, key=lambda r: r.name)]
    ranked = sorted((s for s in scored if s[0] is not None), key=lambda s: s[0], reverse=reverse)  # stable both ways: ties stay A-Z
    return [r for _, r in ranked] + [r for rank, r in scored if rank is None]


def _read_picker_prefs() -> tuple[str, dict[str, bool]]:
    """The saved sort key and the direction each key was last left in (True is reversed).

    Anything not ours is dropped, never an error (a preference never stops the picker): no file, bad JSON, not an object, an
    unknown key or a direction that is not true or false. A file from before the directions (`{"sort": "open"}`) reads as that key in
    its own direction. A bad `reverse` does not cost the saved key.
    """
    try:
        prefs = json.loads(PICKER_PREFS.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, unreadable, not JSON
        return DEFAULT_PICKER_SORT, {}
    if not isinstance(prefs, dict):
        return DEFAULT_PICKER_SORT, {}
    key, reverse = prefs.get("sort"), prefs.get("reverse")
    if not (isinstance(key, str) and key in PICKER_SORTS):  # a list would not even hash
        key = DEFAULT_PICKER_SORT
    if not isinstance(reverse, dict):
        reverse = {}
    return key, {k: v for k, v in reverse.items() if k in PICKER_SORTS and isinstance(v, bool)}


def _read_picker_sort() -> str:
    """The saved sort key (see `_read_picker_prefs`)."""
    return _read_picker_prefs()[0]


def _save_picker_prefs(key: str, reverse: dict[str, bool]) -> None:
    """Write the key and the directions through a temp file and a rename: fzf kills a reload that a second key press makes stale,
    and a plain write killed half-way would leave a truncated file."""
    PICKER_PREFS.parent.mkdir(parents=True, exist_ok=True)
    temp = PICKER_PREFS.with_name(f"{PICKER_PREFS.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps({"sort": key, "reverse": reverse}) + "\n", encoding="utf-8")
    os.replace(temp, PICKER_PREFS)


def _save_picker_sort(key: str) -> None:
    """Save the key and keep the direction each key was left in."""
    _save_picker_prefs(key, _read_picker_prefs()[1])


def _cycled_sort(key: str, step: int) -> str:
    keys = list(PICKER_SORTS)
    return keys[(keys.index(key) + step) % len(keys)]


def _picker_menu(sort: str, now: float, color: bool, reverse: bool = False) -> list[str]:
    """Gather every project and lay the picker out in the order `sort`: the first screen and every reload come from here."""
    return _picker_lines(_gather_all([PROJECTS_DIR / name for name in _project_names()], now), now, color, sort, reverse)


# ---------------------------------------------------------------- the picker's rendering


def _paint(text: str, sgr: str, color: bool) -> str:
    """The text in an ANSI style (an SGR code such as "1;33" or "38;5;34"), closed with a reset; plain without colour."""
    return f"\033[{sgr}m{text}\033[0m" if color and sgr and text else text


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _day_counts(times) -> Counter:
    return Counter(datetime.fromtimestamp(t).date() for t in times)


def _ago(ts: float | None, now: float) -> str:
    """4m, 3h, 5d, 6w, 8mo, 2y: how long ago, in the one unit that fits four characters; — for never."""
    if ts is None:
        return "—"
    secs = max(0, now - ts)
    mins, hours, days = int(secs // 60), int(secs // 3600), int(secs // 86400)
    if mins < 1:
        return "now"
    if hours < 1:
        return f"{mins}m"
    if days < 1:
        return f"{hours}h"
    if days < 14:
        return f"{days}d"
    if days < 60:
        return f"{days // 7}w"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days // 365}y"


# Height is the number of the week's seven days with a commit or a Claude session: 0 is a dot, 7 a full block.
# Counting days (not commits) keeps a project that auto-commits all day from drowning one worked on by hand.
BAR_GLYPHS = "·▂▃▄▅▆▇█"


def _week_heights(days: Counter, today: date, weeks: int) -> list[int]:
    """For each of the last `weeks` weeks, the oldest first and this week last, how many of its 7 days had activity (0-7)."""
    monday = _monday(today)
    return [
        sum((monday - timedelta(weeks=back) + timedelta(days=i)) in days for i in range(7)) for back in range(weeks - 1, -1, -1)
    ]


def _activity_bar(days: Counter, today: date, weeks: int = BAR_WEEKS, color: bool = False) -> str:
    """One glyph per week, the oldest first and this week last."""
    return "".join(_paint(BAR_GLYPHS[a], "38;5;34" if a else "2", color) for a in _week_heights(days, today, weeks))


HEAT_SHADES = (238, 22, 28, 34, 40)  # 256-colour codes: no activity, then four greens, as GitHub's contribution graph


def _heat_scale(counts) -> list[int]:
    """The activity counts of the days that had any, sorted: what a day is ranked against.

    A day is shaded by the quartile it ranks into among this project's own busy days, not by its count, so a
    project that auto-commits forty times a day does not flatten one that has two (GitHub shades the same way).
    """
    return sorted(c for c in counts if c)


def _heat_level(count: int, scale: list[int]) -> int:
    """0 for no activity, else 1 to 4: the quartile of `scale` that `count` ranks into (days with fewer commits rank below).

    The busiest day is always 4; ties rank together, so a project with the same count every day is all 1.
    """
    return 1 + 4 * bisect_left(scale, count) // len(scale) if count else 0


def _month_labels(first: date, weeks: int) -> list[tuple[int, str]]:
    """(column, name) for each week that starts a new month; the first one goes when the next is under 2 weeks away."""
    labels, previous = [], None
    for w in range(weeks):
        month = (first + timedelta(weeks=w)).month
        if month != previous:
            labels.append((w, (first + timedelta(weeks=w)).strftime("%b")))
            previous = month
    if len(labels) > 1 and labels[1][0] - labels[0][0] < 2:
        labels.pop(0)
    return labels


def _heatmap(days: Counter, today: date, weeks: int = HEAT_WEEKS, color: bool = False) -> list[str]:
    """GitHub's graph for the project: a month ruler, then Monday to Sunday rows of `weeks` week columns, and a legend."""
    first = _monday(today) - timedelta(weeks=weeks - 1)
    scale = _heat_scale([days.get(first + timedelta(days=i), 0) for i in range(weeks * 7) if first + timedelta(days=i) <= today])
    ruler = [" "] * (weeks * 2 + 3)
    for col, name in _month_labels(first, weeks):
        ruler[col * 2 : col * 2 + 3] = name
    lines = ["    " + "".join(ruler).rstrip()]
    for dow, label in enumerate(("Mon", "", "Wed", "", "Fri", "", "")):
        cells = []
        for w in range(weeks):
            day = first + timedelta(weeks=w, days=dow)
            cells.append("  " if day > today else _paint("■", f"38;5;{HEAT_SHADES[_heat_level(days.get(day, 0), scale)]}", color) + " ")
        lines.append(f"{label:<3} " + "".join(cells).rstrip())
    shades = " ".join(_paint("■", f"38;5;{shade}", color) for shade in HEAT_SHADES)
    lines.append(f"    less {shades} more")
    return lines


ANSI_RE = re.compile(r"\033\[[0-9;]*m")
PICKER_GAP = "  "  # two spaces between columns: fzf cuts the fields at two or more spaces, and the name is the first one


def _git_cell(git: Git, color: bool) -> str:
    """`3 dirty ↑2`: changed entries, then unpushed commits; blank when clean and pushed, `no git` without a repository.

    Single spaces only (two would end the name's fzf field early) and no wide glyph: `_preview_window` measures with len().
    """
    if git.kind in ("no git", "git error"):
        return _paint(git.kind, "2" if git.kind == "no git" else "31", color)
    dirty = _paint(f"{git.changed} dirty", "33", color) if git.changed else ""
    ahead = _paint(f"↑{git.ahead}", "36", color) if git.ahead else ""
    return " ".join(part for part in (dirty, ahead) if part)


def _sort_status(sort: str, color: bool, reverse: bool = False) -> str:
    """The picker's first header line: which order the list is in, and the keys that change it."""
    label = (PICKER_SORTS_REVERSED if reverse else PICKER_SORTS)[sort]
    return _paint("sorted by ", "2", color) + _paint(label, "1", color) + _paint("  ·  ←/→: column  ·  Tab: reverse", "2", color)


def _picker_lines(rows: list[Row], now: float, color: bool = False, sort: str = DEFAULT_PICKER_SORT, reverse: bool = False) -> list[str]:
    """The picker's input: two header lines (fzf's --header-lines=2), `+ New project`, then one line per project.

    The header lines are the order the list is in (see `_sort_status`) and the column titles, the one the list is sorted by in
    bold and the rest dim. `+ New project` stays on top whatever the order. Columns: name, tasks in progress / blocked / open
    (`36 +2`: the files waiting in todo.d/ after the open ones, in a field as wide as the widest, so the next column lines up
    whether or not any row has one) / done this week, the activity bar, how long ago the last activity was, and git when it needs
    attention (changed files, unpushed commits, no repository). Cells are padded before they are painted, and hold single spaces
    only: two would end the name's fzf field.
    """
    today = datetime.fromtimestamp(now).date()
    rows = _sort_rows(rows, sort, now, reverse)
    width = max([len(NEW_PROJECT_SENTINEL), *(len(r.name) for r in rows)])
    bar_title = f"ACTIVITY ({BAR_WEEKS}w)"
    wait_width = max((len(f" +{r.counts.waiting}") for r in rows if r.counts and r.counts.waiting), default=0)

    def number(value, style, size):  # a zero or a missing list is a dim dot, so the busy cells stand out
        return _paint(f"{value or '·':>{size}}", style if value else "2", color)

    def open_cell(counts):
        waiting = f" +{counts.waiting}" if counts.waiting else ""
        return number(counts.todo, "36", 4) + _paint(waiting, "33", color) + " " * (wait_width - len(waiting))

    head = {  # sort key -> its column title; the sorted column's is the bold one
        "name": f"{'NAME':<{width}}", "doing": f"{'DOING':>5}", "blocked": f"{'BLOCKED':>7}", "open": f"{'OPEN':>4}" + " " * wait_width,
        "done": f"{'DONE/WK':>7}", "activity": f"{bar_title:<{BAR_WEEKS}}", "last": f"{'LAST':>4}", "git": "GIT",
    }  # fmt: skip
    titles = PICKER_GAP.join(_paint(title, "1" if key == sort else "2", color) for key, title in head.items())
    lines = [_sort_status(sort, color, reverse), titles, _paint(NEW_PROJECT_SENTINEL, "1;32", color)]
    for row in rows:
        counts = row.counts or Counts(None, None, None)
        cells = [
            _paint(f"{row.name:<{width}}", "1", color),
            number(counts.doing, "1;33", 5),
            number(counts.blocked, "31", 7),
            open_cell(counts),
            number(counts.done_week, "32", 7),
            _activity_bar(_day_counts(row.times), today, BAR_WEEKS, color),
            f"{_ago(row.last, now):>4}",
            _git_cell(row.git, color),
        ]
        lines.append(PICKER_GAP.join(cells).rstrip())
    return lines


def _picked_name(line: str) -> str:
    """The project name in a picker line: the text before the first run of two spaces (see PICKER_GAP)."""
    return re.split(r"  +", ANSI_RE.sub("", line).strip())[0]


# ---------------------------------------------------------------- the picker's preview pane


def _purpose(path: Path) -> str:
    """The first sentence under CLAUDE.md's `## Purpose`; empty when there is none (the scaffold leaves it blank)."""
    try:
        text = (path / "CLAUDE.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    found = re.search(r"^## Purpose[ \t]*\n+(.+)", text, re.MULTILINE)
    if not found or found.group(1).startswith("#"):
        return ""
    sentence = re.split(r"(?<=[.!?])\s", found.group(1).strip(), maxsplit=1)[0]
    return sentence.replace("**", "").replace("`", "")  # the pane shows plain text, so Markdown emphasis would show as stars


def _git_line(path: Path, color: bool) -> str:
    """Branch, whether it is clean, and how far it is from its upstream."""
    if not (path / ".git").exists():
        return _paint("no git", "2", color)
    lines = _status_lines(path)
    if lines is None:
        return _paint("git error", "31", color)
    head, *changed = lines
    branch, _, upstream = head[3:].partition("...")  # `## main...origin/main [ahead 1]`, or `## No commits yet on main`
    state = _paint(f"{len(changed)} changed", "33", color) if changed else _paint("clean", "2", color)
    sync = re.search(r"\[(.*)\]", upstream)
    return "  ".join([branch, state, *([sync.group(1)] if sync else [])])


def _recent_commits(path: Path, now: float, width: int, n: int = RECENT_COMMITS) -> list[str]:
    if not (path / ".git").exists():
        return []
    result = _git(path, "log", f"-{n}", "--format=%at%x09%s", capture_output=True, text=True)
    lines = []
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        stamp, _, subject = line.partition("\t")
        lines.append(f"{_ago(float(stamp), now):>4}  {_s_todo().clip(subject, max(width - 6, 10))}")
    return lines


def _preview_text(path: Path, now: float, columns: int = 60, color: bool = False) -> str:
    """What the picker's right-hand pane shows: purpose, git, the head of the task list, the heat map, the last commits."""
    s = _s_todo()
    today = datetime.fromtimestamp(now).date()
    out = []
    purpose = _purpose(path)
    if purpose:
        out += [_paint(s.clip(purpose, columns), "3", color), ""]
    out += [_git_line(path, color), ""]
    todo = path / "TODO.md"
    try:
        out.append(s.render_head(s.parse(s.read_lines(todo)), None, s.project_name(todo), color=color, waiting=len(s.inbox_files(todo))))
    except FileNotFoundError:
        out.append(_paint("no TODO.md yet (opening the project creates it)", "2", color))
    except Exception as err:  # e.g. invalid UTF-8: say so, the pane is for looking, not for failing
        out.append(_paint(f"TODO.md unreadable: {err}", "31", color))
    weeks = max(4, min(HEAT_WEEKS, (columns - 5) // 2))
    commits, sessions = _commit_times(path), _session_times(path)
    window = _monday(today) - timedelta(weeks=weeks - 1)

    def in_window(times):
        return [t for t in times if datetime.fromtimestamp(t).date() >= window]

    days = _day_counts(commits + sessions)
    summary = (
        f"{len(in_window(commits))} commits · {len(in_window(sessions))} Claude sessions · "
        f"{sum(d >= window for d in days)} active days"
    )
    out += ["", _paint(f"ACTIVITY  last {weeks} weeks: {summary}", "1", color), *_heatmap(days, today, weeks, color)]
    recent = _recent_commits(path, now, columns)
    if recent:
        out += ["", _paint("RECENT COMMITS", "1", color), *recent]
    return "\n".join(out)


PREVIEW_MIN = 50  # columns the heat map needs to show a useful number of weeks
PREVIEW_MAX = 80
FZF_CHROME = 10  # measured: the outer border, the pointer, the list's scrollbar and the preview's own border and scrollbar


def _preview_window(menu_lines: list[str], columns: int) -> str:
    """fzf's `--preview-window`: beside the list when the terminal has room for both, else under it.

    fzf's own `<N(...)` fallback compares the preview's width, not the terminal's, and a percentage cannot
    promise the list the width its columns need, so the room left of the list decides here.
    """
    list_width = max(len(ANSI_RE.sub("", line)) for line in menu_lines) + FZF_CHROME
    room = columns - list_width
    return f"right,{min(room, PREVIEW_MAX)},border-left" if room >= PREVIEW_MIN else "down,50%,border-top"


def _picker_action(script: str, flag: str) -> str:
    """fzf's action for Right and Left (`--cycle next|prev`) and Tab (`--flip`): re-run the script, which changes the saved order and
    prints the list again.

    `first` puts the cursor back on top, where the new order starts: a reload leaves it at the old row number, on a different
    project. `reload` is fzf 0.20 and `first` 0.25 (2020).
    """
    return f"reload({script} picker-list {flag})+first"


def _interactive_pick(where: str = "same"):
    sort, reverse = _read_picker_prefs()
    menu_lines = _picker_menu(sort, time.time(), _s_todo().use_color(), reverse.get(sort, False))
    menu = "\n".join(menu_lines)
    # fzf runs the preview and the reloads through `$SHELL -c`, which has no `tn()` function, so the interpreter is the command.
    script = shlex.join(TN)
    result = subprocess.run(
        [
            "fzf",
            "--ansi",
            "--prompt=tn> ",
            "--height=80%",
            "--reverse",
            "--border",
            "--header-lines=2",
            "--delimiter=  +",  # fields end at two or more spaces ...
            "--nth=1",  # ... so typing matches the name, not "dirty" or a count
            "--tiebreak=index",  # typing ranks by match; equal matches stay in the picked order, not shortest line first
            # Right and Left no longer move the cursor in the query (Ctrl-B and Ctrl-F still do); Shift-Tab is Tab's twin
            f"--bind=right:{_picker_action(script, '--cycle next')}",
            f"--bind=left:{_picker_action(script, '--cycle prev')}",
            f"--bind=tab:{_picker_action(script, '--flip')}",
            f"--bind=btab:{_picker_action(script, '--flip')}",
            f"--preview={script} preview {{1}}",
            # the list's width, not the status line's: that one changes with the order and the layout is fixed at the start
            f"--preview-window={_preview_window(menu_lines[1:], shutil.get_terminal_size().columns)}",
        ],
        input=menu,
        capture_output=True,
        text=True,
    )
    if result.returncode == 2:  # fzf's own error, e.g. an older fzf that rejects an option; 1 is no match, 130 a cancel
        raise click.ClickException(f"fzf failed: {result.stderr.strip() or 'exit status 2'}")
    selection = _picked_name(result.stdout)
    if not selection:
        return  # cancelled (Esc/Ctrl-C)

    if selection == NEW_PROJECT_SENTINEL:
        name = click.prompt("New project name")
        path = _scaffold(name)
        click.echo(str(path))
    else:
        path = PROJECTS_DIR / selection

    _open_project(path, where=where)


_WHERE_VALUES = ("split", "window", "same")


def _normalize_where(ctx, param, value):
    if value is None:  # `open` without its own -w: it takes the group's
        return None
    v = value.lower()
    for full in _WHERE_VALUES:
        if full.startswith(v):
            return full
    raise click.BadParameter(f"{value!r}; expected same, split, or window (or a prefix like s/w)")


WHERE_OPTION = click.option(
    "--where",
    "-w",
    default="same",
    callback=_normalize_where,
    shell_complete=_complete_where,
    help="Where to open: same (default, runs here), split, or window. Abbreviations like s/w work.",
)


@click.group(invoke_without_command=True)
@WHERE_OPTION
@click.pass_context
def cli(ctx, where):
    """With no command, pick a project with fzf and open it; `tn --help` lists every command."""
    if ctx.invoked_subcommand is None:
        _interactive_pick(where=where)


def main(argv: list[str]) -> int:
    """Run the group as `tn` and return its exit status: click ends every run with SystemExit, `tn`'s `main` returns a number."""
    try:
        cli.main(args=argv, prog_name="tn")
    except SystemExit as stop:
        if stop.code is None or isinstance(stop.code, int):
            return stop.code or 0
        print(stop.code, file=sys.stderr)  # sys.exit("message"), which Python itself would print
        return 1
    return 0


class Project(NamedTuple):
    name: str
    git: str
    has_claude_md: bool
    created: float
    touched: float
    size: int


# Needs-attention first: uncommitted work, then trouble, then no repo at all, then clean.
_GIT_ORDER = {"dirty": 0, "git error": 1, "no git": 2, "clean": 3}

# key -> (what to sort on, whether the natural order is descending). Like `ls -t` / `ls -S`,
# dates and sizes start with the newest / biggest; names and git status start at the top.
_SORTS = {
    "name": (lambda p: p.name, False),
    "touched": (lambda p: p.touched, True),
    "created": (lambda p: p.created, True),
    "size": (lambda p: p.size, True),
    "git": (lambda p: _GIT_ORDER.get(p.git, len(_GIT_ORDER)), False),
}
SORT_KEYS = tuple(_SORTS)

# What `tn ls` does with no --sort: `-s touched -r`, the least recently touched first, so the
# project you worked on last sits right above the prompt (like `ls -tr`).
DEFAULT_SORT, DEFAULT_REVERSE = "touched", True


def _sort_projects(projects: list[Project], key: str, reverse: bool = False) -> list[Project]:
    value, descending = _SORTS[key]
    # sorted() is stable in both directions, so ties keep the name order they came in.
    return sorted(projects, key=value, reverse=descending != reverse)


def _complete_sort(ctx, param, incomplete):
    return [CompletionItem(v) for v in SORT_KEYS if v.startswith(incomplete.lower())]


def _normalize_sort(ctx, param, value):
    if value is None:  # no --sort: list_projects falls back to DEFAULT_SORT
        return None
    v = value.lower()
    for full in SORT_KEYS:
        if full.startswith(v):
            return full
    raise click.BadParameter(f"{value!r}; expected {', '.join(SORT_KEYS)} (or a prefix like t/c/s)")


def _load_project(path: Path, scan: tuple[float, int]) -> Project:
    touched, size = scan
    return Project(path.name, _git_status(path), (path / "CLAUDE.md").exists(), _created(path), touched, size)


def _load_projects() -> list[Project]:
    """One Project per folder, in name order.

    The walks of all the projects share one pool of processes (`_scan_many`, which forks, so it runs before the threads), so a
    project with 250k files is split across them. `git status` waits on the disk, so threads make `ls` as slow as the slowest.
    """
    paths = sorted(p for p in PROJECTS_DIR.iterdir() if p.is_dir())
    scans = _scan_many(paths)
    with ThreadPoolExecutor() as pool:
        return list(pool.map(_load_project, paths, scans))


@cli.command("list")
@click.option(
    "--sort",
    "-s",
    "sort_key",
    default=None,
    callback=_normalize_sort,
    shell_complete=_complete_sort,
    help=f"Sort by {', '.join(SORT_KEYS)}. Abbreviations like t/c/s work. Dates and sizes start "
    "with the newest/biggest, git with dirty first. Default: touched, oldest first (-s touched -r).",
)
@click.option("--reverse", "-r", is_flag=True, help="Reverse the sort order (of the default too).")
def list_projects(sort_key, reverse):
    """List all projects with quick status, the most recently touched last."""
    if sort_key is None:
        # The default is a whole order, `-s touched -r`; -r alone flips it back to newest first.
        sort_key, reverse = DEFAULT_SORT, DEFAULT_REVERSE != reverse
    projects = _load_projects()
    if not projects:
        click.echo(f"No projects found in {PROJECTS_DIR}")
        return
    rows = [
        (p.name, p.git, "yes" if p.has_claude_md else "no", _day(p.created), _day(p.touched), _human_size(p.size))
        for p in _sort_projects(projects, sort_key, reverse)
    ]
    header = ("NAME", "GIT", "CLAUDE.MD", "CREATED", "LAST TOUCHED", "SIZE")
    widths = [max(len(cell) for cell in col) for col in zip(header, *rows)]
    right = {5}  # SIZE lines up on its units
    for line in (header, *rows):
        cells = [c.rjust(w) if i in right else c.ljust(w) for i, (c, w) in enumerate(zip(line, widths))]
        click.echo("  ".join(cells))


cli.add_command(list_projects, name="ls")


@cli.command(
    "new",
    help=f"Scaffold a new project folder under {PROJECTS_DIR}: a starter CLAUDE.md and git init. "
    "With new_tab_color = true in config.toml it also writes an .envrc that sets an iTerm2 tab colour no other project has.",
)
@click.argument("name")
def new_project(name):
    click.echo(str(_scaffold(name)))


@cli.command("open")
@click.argument("name", shell_complete=_complete_project_name)
@click.option(
    "--where",
    "-w",
    callback=_normalize_where,
    shell_complete=_complete_where,
    help="Where to open: same, split, or window; abbreviations like s/w work. Default: the -w before `open`, else same.",
)
@click.pass_context
def open_project(ctx, name, where):
    """Open the project's TODO.md in $EDITOR (this shell by default); the shell stays in the project."""
    if where is None:  # `tn -w split open X`: the option before the command is the default of this one
        where = ctx.parent.params.get("where", "same") if ctx.parent else "same"
    _open_project(_project_dir(name), where=where)


@cli.command("picker-list", hidden=True)
@click.option("--cycle", type=click.Choice(["next", "prev"]), help="Move the saved sort key one column first (fzf's Right and Left).")
@click.option("--flip", is_flag=True, help="Reverse the sort key's saved direction first (fzf's Tab), after --cycle when both are given.")
def picker_list(cycle, flip):
    """The picker's list for fzf's `reload` (not for typing): the saved order, moved first with --cycle and --flip."""
    sort, reverse = _read_picker_prefs()
    if cycle:
        sort = _cycled_sort(sort, 1 if cycle == "next" else -1)
    if flip:
        reverse[sort] = not reverse.get(sort, False)
    if cycle or flip:
        # Saved before the slow part: fzf kills this process when the next key arrives, and the key press still counts.
        _save_picker_prefs(sort, reverse)
    color = _s_todo().use_color()
    # fzf reads this through a pipe, which click.echo would strip of colour (see `preview`).
    click.echo("\n".join(_picker_menu(sort, time.time(), color, reverse.get(sort, False))), color=color)


@cli.command("preview", hidden=True)
@click.argument("name")
def preview_project(name):
    """The picker's preview pane for NAME (fzf runs this on every cursor move; not for typing)."""
    name = name.strip()  # fzf's {1} can keep the two-space separator
    if name == NEW_PROJECT_SENTINEL:
        files = "CLAUDE.md, an .envrc with a tab colour of its own, git init" if NEW_TAB_COLOR else "CLAUDE.md, git init"
        click.echo(f"Scaffold a new folder under {PROJECTS_DIR} ({files}), then open its TODO.md.")
        return
    columns = int(os.environ.get("FZF_PREVIEW_COLUMNS") or 60)
    color = _s_todo().use_color()
    # fzf pipes this output, and click.echo strips ANSI from a pipe unless told the reader takes colour (fzf does).
    click.echo(_preview_text(_project_dir(name), time.time(), columns, color=color), color=color)
