"""The picker (`todonauta.picker`, ADR-010): tab completion (project names, subcommands, -w values), `open`, `new`, `ls` sorting and the
fzf picker itself, carried from the author's `proj` (the tests were its own, 257 of them, until ADR-068's port; the `proj()` zsh function's
are `test_cli.py`'s, for `tn.zsh`).

Run: uv run pytest tests/test_picker.py
"""

import importlib.util
import json
import multiprocessing
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from click.shell_completion import ShellComplete

from todonauta import picker as _picker

PICKER_PATH = importlib.util.find_spec("todonauta.picker").origin
SCRIPT_PATH = shlex.join(_picker.TN)  # what fzf's callbacks run: the interpreter and the package, not a script


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    """A fresh `todonauta.picker` pointed at tmp_path, under the module's real name (the scan's process pool pickles its job function by it)."""
    spec = importlib.util.spec_from_file_location("todonauta.picker", PICKER_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "todonauta.picker", module)
    spec.loader.exec_module(module)
    for name in ("Aurelian", "ante-meridian-calendars", "TOMLConfig", "Harbor"):
        (tmp_path / name).mkdir()
    (tmp_path / ".envrc").write_text("")  # a stray file, not a project
    monkeypatch.setattr(module, "PROJECTS_DIR", tmp_path)
    # next to the projects, not in them (it would be listed as one); the real session logs are never read
    monkeypatch.setattr(module, "CLAUDE_PROJECTS", tmp_path.parent / f"{tmp_path.name}-sessions")
    # the saved picker order too, in a folder that does not exist yet (the first save makes it); the real one is never read or written
    monkeypatch.setattr(module, "PICKER_PREFS", tmp_path.parent / f"{tmp_path.name}-config" / "todonauta" / "picker.json")
    # and DONE/WK's cached Monday baseline: a test that leaves one behind must not hand it to the next, nor touch the real ~/.cache
    monkeypatch.setattr(module, "BASELINE_CACHE", tmp_path.parent / f"{tmp_path.name}-cache" / "todonauta" / "done-baseline")
    # `new_tab_color` in config.toml is off by default (ADR-060's amendment of 2026-12-09); the `new` tests below expect the .envrc written
    monkeypatch.setattr(module, "NEW_TAB_COLOR", True)
    return module


def _complete(module, args, incomplete):
    comp = ShellComplete(module.cli, {}, "proj", "_PROJ_COMPLETE")
    return [item.value for item in comp.get_completions(args, incomplete)]


def test_open_completes_all_projects_sorted_and_skips_files(proj):
    assert _complete(proj, ["open"], "") == ["Aurelian", "Harbor", "TOMLConfig", "ante-meridian-calendars"]


def test_open_completes_by_prefix(proj):
    assert _complete(proj, ["open"], "Au") == ["Aurelian"]
    assert _complete(proj, ["open"], "a") == ["Aurelian", "ante-meridian-calendars"]


def test_prefix_is_case_insensitive(proj):
    assert _complete(proj, ["open"], "t") == ["TOMLConfig"]
    assert _complete(proj, ["open"], "AN") == ["ante-meridian-calendars"]


def test_group_level_where_option_does_not_break_name_completion(proj):
    assert _complete(proj, ["-w", "split", "open"], "H") == ["Harbor"]


def test_where_values_complete_after_dash_w(proj):
    assert _complete(proj, ["open", "-w"], "") == ["split", "window", "same"]
    assert _complete(proj, ["open", "-w"], "s") == ["split", "same"]
    assert _complete(proj, ["open", "-w"], "S") == ["split", "same"]


def test_subcommands_complete(proj):
    assert _complete(proj, [], "o") == ["open"]
    assert set(_complete(proj, [], "")) >= {"list", "ls", "new", "open"}


def test_new_has_nothing_to_complete(proj):
    assert _complete(proj, ["new"], "") == []


# ---- proj open: TODO.md in nvim, shell stays in the project -------------------------------------


@pytest.fixture()
def calls(proj, monkeypatch):
    """Record subprocess.run calls instead of running s.todo / nvim."""
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs))

    monkeypatch.setattr(proj.subprocess, "run", fake_run)
    return recorded


def _open(proj, monkeypatch, tmp_path, *args, cd_file=True):
    from click.testing import CliRunner

    target = tmp_path / "cd_file"
    if cd_file:
        monkeypatch.setenv("TN_CD_FILE", str(target))
    else:
        monkeypatch.delenv("TN_CD_FILE", raising=False)
    result = CliRunner().invoke(proj.cli, ["open", *args])
    return result, target


def test_open_hands_the_project_path_to_the_shell_function(proj, calls, monkeypatch, tmp_path):
    (tmp_path / "Harbor" / "TODO.md").write_text("# Current\n")
    result, cd_file = _open(proj, monkeypatch, tmp_path, "Harbor")
    assert result.exit_code == 0
    assert cd_file.read_text() == str(tmp_path / "Harbor")
    assert calls == []  # the function runs nvim, not the script


def test_open_fixes_the_case_of_the_name(proj, calls, monkeypatch, tmp_path):
    # macOS paths are case-insensitive, so `aurelian` would otherwise cd into a lowercase alias
    (tmp_path / "Aurelian" / "TODO.md").write_text("")
    result, cd_file = _open(proj, monkeypatch, tmp_path, "aurelian")
    assert result.exit_code == 0
    assert cd_file.read_text() == str(tmp_path / "Aurelian")


def test_open_without_the_shell_function_runs_nvim_in_the_project(proj, calls, monkeypatch, tmp_path):
    (tmp_path / "Harbor" / "TODO.md").write_text("")
    monkeypatch.setenv("EDITOR", "myedit")
    result, cd_file = _open(proj, monkeypatch, tmp_path, "Harbor", cd_file=False)
    assert result.exit_code == 0
    assert not cd_file.exists()
    assert calls == [(["myedit", "TODO.md"], {"cwd": tmp_path / "Harbor"})]


def test_open_unknown_project_writes_nothing(proj, calls, monkeypatch, tmp_path):
    result, cd_file = _open(proj, monkeypatch, tmp_path, "Nope")
    assert result.exit_code == 1
    assert not cd_file.exists()
    assert calls == []


def test_a_new_window_needs_only_iterm2_and_waits_half_a_second_for_the_close_frame(proj, monkeypatch, tmp_path):
    # `-w window` once imported a patch module from the script's folder, which a copy of the script elsewhere lacks; with
    # the fake below as `iterm2`, any module that patches `iterm2.app` fails to import. iTerm2 never answers the websocket's
    # close frame, so the wait for it is cut from 10 s on the connection itself.
    sent = []

    class Session:
        async def async_send_text(self, text):
            sent.append(text)

    class NewWindow:
        current_tab = type("Tab", (), {"current_session": Session()})

        @staticmethod
        async def async_create(connection):
            return NewWindow()

    connection = SimpleNamespace(websocket=SimpleNamespace(close_timeout=10))

    class FakeIterm2:
        Window = NewWindow

        @staticmethod
        async def async_get_app(connection):
            return object()

        @staticmethod
        def run_until_complete(coro):
            import asyncio

            asyncio.run(coro(connection))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setitem(sys.modules, "iterm2", FakeIterm2)
    monkeypatch.setattr(proj.asyncio, "sleep", no_sleep)
    proj._open_pane(tmp_path / "Harbor", split=False)
    assert connection.websocket.close_timeout == 0.5
    assert len(sent) == 1 and sent[0].endswith(" open Harbor\n")


# ---- aliases: `aliases: HL` in a project's TODO.md front matter (TodoNauta ADR-012) -------------


def _alias(folder, line):
    """The front matter `s.todo` writes, with one more line, as the project's TODO.md."""
    (folder / "TODO.md").write_text(f"---\nproject: {folder.name}\n{line}\n---\n\n# Current\n")


@pytest.mark.parametrize("typed", ["HL", "hl", "Hl"])
def test_open_takes_an_alias_of_a_project(proj, calls, monkeypatch, tmp_path, typed):
    _alias(tmp_path / "Harbor", "aliases: HL")
    result, cd_file = _open(proj, monkeypatch, tmp_path, typed)
    assert result.exit_code == 0
    assert cd_file.read_text() == str(tmp_path / "Harbor")  # the folder the scan found, not tmp_path / "hl"


def test_open_takes_any_alias_of_a_list_of_them(proj, calls, monkeypatch, tmp_path):
    _alias(tmp_path / "Harbor", 'aliases: "HL", h2')
    for typed in ("HL", "h2"):
        _, cd_file = _open(proj, monkeypatch, tmp_path, typed)
        assert cd_file.read_text() == str(tmp_path / "Harbor")


def test_a_folder_name_beats_an_alias(proj, calls, monkeypatch, tmp_path):
    _alias(tmp_path / "Harbor", "aliases: Aurelian")  # claims another project's folder name
    _, cd_file = _open(proj, monkeypatch, tmp_path, "Aurelian")
    assert cd_file.read_text() == str(tmp_path / "Aurelian")


def test_an_alias_two_projects_claim_opens_neither(proj, calls, monkeypatch, tmp_path):
    _alias(tmp_path / "Harbor", "aliases: X")
    _alias(tmp_path / "TOMLConfig", "aliases: x")
    result, cd_file = _open(proj, monkeypatch, tmp_path, "X")
    assert result.exit_code == 1  # a caller falls back to the picker on a failure
    assert "claimed by Harbor and TOMLConfig" in result.output
    assert not cd_file.exists() and calls == []


def test_open_does_not_resolve_an_alias_outside_the_projects_folder(proj, calls, monkeypatch, tmp_path):
    """myhost.local/proj/<name> hands the name to `proj open`: a folder outside the projects folder must stay out of reach."""
    home = tmp_path.parent / f"{tmp_path.name}-home"
    (home / "Projects" / "Secret").mkdir(parents=True)
    _alias(home / "Projects" / "Secret", "aliases: SX")
    monkeypatch.setenv("HOME", str(home))
    result, cd_file = _open(proj, monkeypatch, tmp_path, "SX")
    assert result.exit_code == 1 and "No such project: SX" in result.output
    assert not cd_file.exists() and calls == []


@pytest.mark.parametrize("bad", ["aliases: ", "aliases: a:b", "alias: HL"])
def test_open_ignores_an_alias_it_cannot_use(proj, calls, monkeypatch, tmp_path, bad):
    _alias(tmp_path / "Harbor", bad)
    result, cd_file = _open(proj, monkeypatch, tmp_path, "HL")
    assert result.exit_code == 1 and not cd_file.exists()


def test_open_with_an_unreadable_list_still_opens_by_name(proj, calls, monkeypatch, tmp_path):
    (tmp_path / "Harbor" / "TODO.md").write_bytes(b"\xff\xfe not utf-8")
    result, cd_file = _open(proj, monkeypatch, tmp_path, "Aurelian")
    assert result.exit_code == 0 and cd_file.read_text() == str(tmp_path / "Aurelian")


def test_preview_takes_an_alias_too(proj, monkeypatch, tmp_path):
    from click.testing import CliRunner

    _alias(tmp_path / "Harbor", "aliases: HL")
    monkeypatch.setattr(proj, "_preview_text", lambda path, *args, **kwargs: f"preview of {path.name}")
    assert CliRunner().invoke(proj.cli, ["preview", "hl"]).output.strip() == "preview of Harbor"


def test_new_refuses_a_name_that_is_an_alias(proj, tmp_path):
    from click.testing import CliRunner

    _alias(tmp_path / "Harbor", "aliases: HL")
    result = CliRunner().invoke(proj.cli, ["new", "hl"])
    assert result.exit_code == 1 and "alias" in result.output and "Harbor" in result.output
    assert not (tmp_path / "hl").exists()
    assert CliRunner().invoke(proj.cli, ["new", "Fresh"]).exit_code == 0 and (tmp_path / "Fresh" / "CLAUDE.md").exists()


def test_new_refuses_a_name_two_projects_claim(proj, tmp_path):
    from click.testing import CliRunner

    _alias(tmp_path / "Harbor", "aliases: X")
    _alias(tmp_path / "TOMLConfig", "aliases: X")
    result = CliRunner().invoke(proj.cli, ["new", "X"])
    assert result.exit_code == 1 and "Harbor and TOMLConfig" in result.output and not (tmp_path / "X").exists()


# ---- proj new: the .envrc's tab colour (TodoNauta ADR-060) ---------------------------------------


def _new(proj, tmp_path, name):
    from click.testing import CliRunner

    result = CliRunner().invoke(proj.cli, ["new", name])
    assert result.exit_code == 0, result.output
    assert result.output == f"{tmp_path / name}\n"  # the bare path, which callers read
    return tmp_path / name


def _tab_color_of(path):
    text = (path / ".envrc").read_text()
    match = re.fullmatch(r'export iterm_tab_color="(\d{1,3}) (\d{1,3}) (\d{1,3})"\n', text)
    assert match, text
    color = tuple(int(n) for n in match.groups())
    assert all(0 <= n <= 255 for n in color)
    return color


def test_tab_colours_in_use_read_names_and_numbers_of_projects_and_sub_folders_and_skip_the_rest(proj, tmp_path):
    (tmp_path / ".envrc").write_text('export iterm_tab_color="1 2 3"\n')  # the projects folder's own: not a project
    (tmp_path / "Aurelian" / ".envrc").write_text('export iterm_background=green\nexport iterm_tab_color="0 140 70"\n')
    (tmp_path / "Harbor" / ".envrc").write_text("export iterm_tab_color=Purple  # a name\n")
    (tmp_path / "TOMLConfig" / "Shed").mkdir()
    (tmp_path / "TOMLConfig" / "Shed" / ".envrc").write_text("iterm_tab_color='60 50 160'\n")
    (tmp_path / "ante-meridian-calendars" / ".envrc").write_text('export iterm_tab_color="banana"\nexport iterm_tab_color="0 0 256"\n')
    (tmp_path / "Bytes").mkdir()
    (tmp_path / "Bytes" / ".envrc").write_bytes(b'export iterm_tab_color="9 9 9"\n\xff\n')  # not UTF-8
    (tmp_path / "Deep" / "a" / "b").mkdir(parents=True)
    (tmp_path / "Deep" / "a" / "b" / ".envrc").write_text('export iterm_tab_color="4 5 6"\n')  # three levels down
    assert sorted(proj._tab_colors_in_use()) == sorted([(0, 140, 70), (130, 60, 190), (60, 50, 160), (0, 0, 255)])


def test_new_writes_an_envrc_whose_colour_is_far_from_one_a_sub_folder_uses(proj, tmp_path):
    taken = proj._new_tab_color()  # what an empty projects folder would get
    (tmp_path / "TOMLConfig" / "Shed").mkdir()
    (tmp_path / "TOMLConfig" / "Shed" / ".envrc").write_text(f'export iterm_tab_color="{" ".join(map(str, taken))}"\n')
    assert proj._color_distance(_tab_color_of(_new(proj, tmp_path, "Fresh")), taken) > 100


def test_ten_new_projects_in_a_row_get_clear_colours_far_from_each_other_and_from_the_shells(proj, tmp_path):
    colors = [_tab_color_of(_new(proj, tmp_path, f"P{i}")) for i in range(10)]  # each sees the .envrc of the ones before
    assert min(proj._color_distance(a, b) for i, a in enumerate(colors) for b in colors[i + 1 :]) > 100
    for color in colors:
        assert max(color) >= 140 and max(color) - min(color) >= 60, color  # not dark, not grey
        assert min(proj._color_distance(color, shell) for shell in proj.SHELL_TAB_COLORS) > 100, color


# ---- proj ls: sorting ---------------------------------------------------------------------------

DAY = 86400
KB = 1024


def _set_time(path, ts):
    os.utime(path, (ts, ts))


def _backdate_birth(path, ts):
    """macOS moves a file's birth time back when its mtime is set earlier than it."""
    _set_time(path, ts)
    if abs(path.stat().st_birthtime - ts) > 1:
        pytest.skip("this filesystem does not move the birth time back with utime")


def _put(path, kb, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (kb * KB))
    _set_time(path, mtime)


@pytest.fixture()
def listing(proj, monkeypatch, tmp_path):
    """The four fixture projects, each ordered differently by touched, size, created and git.

        touched (newest first): Harbor, ante, Aurelian, TOMLConfig
        size (biggest first):   TOMLConfig, Aurelian, Harbor, ante
        created (newest first): Aurelian, TOMLConfig, ante, Harbor
        git (dirty first):      Harbor, TOMLConfig, then Aurelian and ante (clean, name order)
    """
    now = time.time()
    for name, kb, touched_ago in [
        ("Harbor", 100, 1),
        ("ante-meridian-calendars", 50, 2),
        ("Aurelian", 200, 3),
        ("TOMLConfig", 300, 4),
    ]:
        _put(tmp_path / name / "data", kb, now - touched_ago * DAY)
    for name, created_ago in [("Aurelian", 10), ("TOMLConfig", 20), ("ante-meridian-calendars", 30), ("Harbor", 40)]:
        _backdate_birth(tmp_path / name, now - created_ago * DAY)
    git = {"Harbor": "dirty", "TOMLConfig": "no git", "Aurelian": "clean", "ante-meridian-calendars": "clean"}
    monkeypatch.setattr(proj, "_git_status", lambda path: git[path.name])

    def run(*args):
        from click.testing import CliRunner

        result = CliRunner().invoke(proj.cli, ["ls", *args])
        names = [line.split()[0] for line in result.output.splitlines()[1:]] if result.exit_code == 0 else []
        return result, names

    return run


def test_ls_default_order_is_touched_oldest_first(listing):
    result, names = listing()
    assert result.exit_code == 0
    assert names == ["TOMLConfig", "Aurelian", "ante-meridian-calendars", "Harbor"]
    assert names == listing("-s", "touched", "-r")[1]


def test_ls_reverse_alone_flips_the_default_to_newest_first(listing):
    for flag in ("-r", "--reverse"):
        assert listing(flag)[1] == ["Harbor", "ante-meridian-calendars", "Aurelian", "TOMLConfig"]
    assert listing("-r")[1] == listing("-s", "touched")[1]


def test_ls_giving_a_sort_key_drops_the_default_reversal(listing):
    # `-s size` is still biggest first, not the default's reversed order
    assert listing("-s", "size")[1] == ["TOMLConfig", "Aurelian", "Harbor", "ante-meridian-calendars"]
    assert listing("-s", "name")[1] == ["Aurelian", "Harbor", "TOMLConfig", "ante-meridian-calendars"]


@pytest.mark.parametrize(
    "args, expected",
    [
        (["-s", "name"], ["Aurelian", "Harbor", "TOMLConfig", "ante-meridian-calendars"]),
        (["-s", "touched"], ["Harbor", "ante-meridian-calendars", "Aurelian", "TOMLConfig"]),
        (["-s", "size"], ["TOMLConfig", "Aurelian", "Harbor", "ante-meridian-calendars"]),
        (["-s", "created"], ["Aurelian", "TOMLConfig", "ante-meridian-calendars", "Harbor"]),
        (["-s", "git"], ["Harbor", "TOMLConfig", "Aurelian", "ante-meridian-calendars"]),
    ],
)
def test_ls_sorts_by_each_key_in_its_natural_direction(listing, args, expected):
    result, names = listing(*args)
    assert result.exit_code == 0
    assert names == expected


@pytest.mark.parametrize(
    "key, expected",
    [
        ("name", ["ante-meridian-calendars", "TOMLConfig", "Harbor", "Aurelian"]),
        ("touched", ["TOMLConfig", "Aurelian", "ante-meridian-calendars", "Harbor"]),
        ("size", ["ante-meridian-calendars", "Harbor", "Aurelian", "TOMLConfig"]),
        ("created", ["Harbor", "ante-meridian-calendars", "TOMLConfig", "Aurelian"]),
        # reversed git puts clean first; the two clean projects keep their name order
        ("git", ["Aurelian", "ante-meridian-calendars", "TOMLConfig", "Harbor"]),
    ],
)
def test_ls_reverse_flips_the_order(listing, key, expected):
    for flag in ("-r", "--reverse"):
        _, names = listing("-s", key, flag)
        assert names == expected


@pytest.mark.parametrize("prefix, key", [("n", "name"), ("t", "touched"), ("c", "created"), ("s", "size"), ("g", "git")])
def test_ls_sort_key_accepts_a_prefix_in_any_case(listing, prefix, key):
    assert listing("-s", prefix.upper())[1] == listing("--sort", key)[1]


def test_ls_rejects_an_unknown_sort_key(listing):
    result, _ = listing("-s", "bogus")
    assert result.exit_code == 2
    assert "expected name, touched, created, size, git" in result.output


@pytest.mark.usefixtures("listing")  # the four projects with their files
def test_list_and_ls_are_the_same_command(proj):
    from click.testing import CliRunner

    ls = CliRunner().invoke(proj.cli, ["ls", "-s", "size"]).output
    list_ = CliRunner().invoke(proj.cli, ["list", "-s", "size"]).output
    assert ls == list_ != ""


def test_ls_table_shows_the_dates_and_the_size(listing, tmp_path):
    result, _ = listing("-s", "size")
    header, first = result.output.splitlines()[:2]
    assert header.split() == ["NAME", "GIT", "CLAUDE.MD", "CREATED", "LAST", "TOUCHED", "SIZE"]
    day = lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts))  # noqa: E731
    created = day((tmp_path / "TOMLConfig").stat().st_birthtime)
    touched = day((tmp_path / "TOMLConfig" / "data").stat().st_mtime)
    assert first.split() == ["TOMLConfig", "no", "git", "no", created, touched, "300K"]
    # the SIZE column is right-aligned: every line ends at the same column
    assert len({len(line) for line in result.output.splitlines()}) == 1


def test_ls_with_no_projects(proj, monkeypatch, tmp_path):
    from click.testing import CliRunner

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(proj, "PROJECTS_DIR", empty)
    result = CliRunner().invoke(proj.cli, ["ls", "-s", "size"])
    assert result.exit_code == 0
    assert "No projects found" in result.output


def test_load_projects_works_on_all_the_projects_at_once_and_keeps_the_name_order(proj, monkeypatch):
    # The walk and `git status` wait on the disk, so `proj ls` should take as long as the slowest project, not the sum of them.
    # A serial load sits at the barrier until it breaks (BrokenBarrierError); only all four at once get through it.
    names = proj._project_names()
    barrier = threading.Barrier(len(names), timeout=10)

    def git(path):
        barrier.wait()
        if path.name == names[0]:
            time.sleep(0.2)  # the first project finishes last, and the list still starts with it
        return "clean"

    monkeypatch.setattr(proj, "_git_status", git)
    assert [p.name for p in proj._load_projects()] == names


def test_sort_values_complete_after_dash_s(proj):
    assert _complete(proj, ["ls", "-s"], "") == ["name", "touched", "created", "size", "git"]
    assert _complete(proj, ["ls", "--sort"], "C") == ["created"]
    assert _complete(proj, ["list", "-s"], "s") == ["size"]


def test_sort_projects_breaks_ties_by_the_incoming_name_order(proj):
    row = lambda name, size: proj.Project(name, "clean", True, 0.0, 0.0, size)  # noqa: E731
    rows = [row("a", 5), row("b", 9), row("c", 5), row("d", 9)]
    assert [p.name for p in proj._sort_projects(rows, "size")] == ["b", "d", "a", "c"]
    assert [p.name for p in proj._sort_projects(rows, "size", reverse=True)] == ["a", "c", "b", "d"]


def test_sort_projects_puts_an_unknown_git_status_last(proj):
    rows = [proj.Project(n, g, True, 0.0, 0.0, 0) for n, g in [("a", "weird"), ("b", "clean"), ("c", "dirty")]]
    assert [p.name for p in proj._sort_projects(rows, "git")] == ["c", "b", "a"]


# ---- proj ls: what a project's date and size are measured from ---------------------------------


def test_scan_ignores_git_for_the_date_but_counts_it_in_the_size(proj, tmp_path):
    now = time.time()
    _put(tmp_path / "p" / "notes.md", 8, now - 5 * DAY)
    _put(tmp_path / "p" / ".git" / "objects" / "pack", 64, now - 1 * DAY)  # a fetch an hour ago
    _put(tmp_path / "p" / "sub" / "vendor" / ".git" / "index", 64, now)  # a nested repo
    touched, size = proj._scan(tmp_path / "p")
    assert touched == pytest.approx(now - 5 * DAY, abs=1)
    assert size >= (8 + 64 + 64) * KB


def test_scan_size_is_disk_usage_not_file_length(proj, tmp_path):
    # like `du`: a sparse 10 MB file takes (almost) nothing, a tiny file takes a whole block
    (tmp_path / "p").mkdir()
    with open(tmp_path / "p" / "sparse", "wb") as f:
        f.truncate(10 * KB * KB)
    (tmp_path / "p" / "tiny").write_bytes(b"x")
    if (tmp_path / "p" / "sparse").lstat().st_blocks * 512 > KB * KB:
        pytest.skip("this filesystem has no sparse files")
    size = proj._scan(tmp_path / "p")[1]
    assert (tmp_path / "p" / "tiny").lstat().st_blocks * 512 <= size < KB * KB


def test_scan_counts_dot_github_and_gitignore_as_project_files(proj, tmp_path):
    now = time.time()
    _put(tmp_path / "p" / "old", 1, now - 9 * DAY)
    _put(tmp_path / "p" / ".github" / "ci.yml", 1, now - 2 * DAY)
    _put(tmp_path / "p" / "sub" / ".gitignore", 1, now - 3 * DAY)
    assert proj._scan(tmp_path / "p")[0] == pytest.approx(now - 2 * DAY, abs=1)


def test_scan_of_a_project_without_files_uses_the_folder_mtime(proj, tmp_path):
    (tmp_path / "p").mkdir()
    _set_time(tmp_path / "p", time.time() - 7 * DAY)
    touched, size = proj._scan(tmp_path / "p")
    assert touched == pytest.approx(time.time() - 7 * DAY, abs=2)
    assert size == 0


def test_scan_survives_a_broken_symlink_and_an_unreadable_folder(proj, tmp_path):
    now = time.time()
    _put(tmp_path / "p" / "ok", 4, now - 2 * DAY)
    (tmp_path / "p" / "dangling").symlink_to(tmp_path / "nowhere")
    locked = tmp_path / "p" / "locked"
    _put(locked / "hidden", 4, now)
    locked.chmod(0)
    try:
        touched, size = proj._scan(tmp_path / "p")
    finally:
        locked.chmod(0o755)
    assert touched >= now - 2 * DAY - 1  # the symlink itself counts as a file; the locked folder is skipped
    assert size >= 4 * KB


def _serial_scan(path):
    """The walk `_scan` was before it was split across processes: the reference the split one has to equal, to the last byte."""
    prefix = str(path)
    newest, size, seen = 0.0, 0, False
    for root, _dirs, files in os.walk(prefix):
        in_git = "/.git/" in root[len(prefix) :] + "/"
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            size += st.st_blocks * 512
            if not in_git:
                newest, seen = max(newest, st.st_mtime), True
    return (newest if seen else path.stat().st_mtime), size


def test_scan_counts_what_the_serial_walk_counted(proj, tmp_path, monkeypatch):
    monkeypatch.setattr(proj, "SCAN_BATCH", 4)  # so the folder of 11 files below is handed on in batches
    now = time.time()
    p = tmp_path / "p"
    _put(p / "a", 3, now - 9 * DAY)
    _put(p / "deep" / "er" / "b", 5, now - 4 * DAY)
    _put(p / ".git" / "objects" / "pack", 64, now)
    _put(p / "vendor" / ".git" / "index", 64, now)  # a nested repository
    for n in range(11):
        _put(p / "many" / f"f{n}", 1, now - 6 * DAY - n)
    (p / "link-to-folder").symlink_to(p / "deep")  # neither entered nor counted
    (p / "link-to-file").symlink_to(p / "a")  # counts as itself
    (p / "dangling").symlink_to(p / "nowhere")
    scanned = proj._scan(p)
    assert scanned == _serial_scan(p)
    assert scanned[1] >= (3 + 5 + 64 + 64 + 11) * KB  # it did count the files, so the equality is not two empty walks


def test_scan_many_keeps_the_projects_apart_and_in_order(proj, tmp_path):
    now = time.time()
    _put(tmp_path / "one" / "f", 4, now - 3 * DAY)
    _put(tmp_path / "two" / "f", 8, now - 1 * DAY)
    (tmp_path / "empty").mkdir()
    paths = [tmp_path / "one", tmp_path / "two", tmp_path / "empty"]
    scanned = proj._scan_many(paths)
    assert scanned == [_serial_scan(p) for p in paths]
    assert scanned[0][1] < scanned[1][1] and scanned[0][0] < scanned[1][0]


def test_scan_reads_sibling_folders_at_the_same_time(proj, tmp_path, monkeypatch):
    # Walked one at a time, the first folder sits at the barrier until it breaks (BrokenBarrierError); only four at once get through.
    for n in range(4):
        _put(tmp_path / "p" / f"sibling{n}" / "f", 1, time.time())
    barrier = multiprocessing.get_context("fork").Barrier(4, timeout=5)
    real, parent = os.scandir, os.getpid()

    def scandir(top):
        if os.getpid() != parent and os.path.basename(top).startswith("sibling"):
            barrier.wait()
        return real(top)

    monkeypatch.setattr(proj, "SCAN_PROCESSES", 4)
    monkeypatch.setattr(os, "scandir", scandir)
    assert proj._scan(tmp_path / "p")[1] >= 4 * KB


def test_scan_splits_the_files_of_one_big_folder_across_processes(proj, tmp_path, monkeypatch):
    # Search has two folders of 48k files: a walk that gives a folder to one process leaves it the whole wait. Four batches of
    # a folder have to be `lstat`-ed at once; one process at a time, the first batch sits at the barrier until it breaks.
    big = tmp_path / "p" / "big"
    for n in range(40):
        _put(big / f"f{n}", 1, time.time())
    barrier = multiprocessing.get_context("fork").Barrier(4, timeout=5)
    real, parent, waited = os.lstat, os.getpid(), []  # `waited` is each process's own copy: each waits once, on its first batch

    def lstat(path, *args, **kwargs):
        if os.getpid() != parent and str(path).startswith(str(big)) and not waited:
            waited.append(path)
            barrier.wait()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(proj, "SCAN_BATCH", 10)
    monkeypatch.setattr(proj, "SCAN_PROCESSES", 4)
    monkeypatch.setattr(os, "lstat", lstat)
    assert proj._scan(tmp_path / "p")[1] >= 40 * KB


@pytest.mark.parametrize(
    "n, text",
    [
        (0, "0B"),
        (512, "512B"),
        (4096, "4.0K"),
        (10 * KB, "10K"),
        (380 * KB, "380K"),
        (int(1.5 * KB**2), "1.5M"),
        (380 * KB**2, "380M"),
        (int(1.5 * KB**3), "1.5G"),
        (5000 * KB**3, "5000G"),
    ],
)
def test_human_size(proj, n, text):
    assert proj._human_size(n) == text


# ---- the picker: rows, activity bar, heat map, selection, preview --------------------------------

import re
import subprocess
from collections import Counter
from datetime import date, datetime
from types import SimpleNamespace

NOW = datetime(2026, 11, 27, 12, 0).timestamp()  # a Friday; its week starts Monday 2026-11-23
TODAY = date(2026, 11, 27)
ESC = re.compile(r"\033\[[0-9;]*m")


def _git(repo, *args, when=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{when} 12:00:00 +0000"
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _repo(path, *commit_days):
    """A git repository with one commit (subject `work N`) on each given day, YYYY-MM-DD."""
    path.mkdir(exist_ok=True)
    _git(path, "init", "-q")
    for i, day in enumerate(commit_days):
        (path / f"f{i}").write_text(str(i))
        _git(path, "add", ".")
        _git(path, "commit", "-q", "-m", f"work {i}", when=day)
    return path


@pytest.mark.parametrize(
    "seconds, text",
    [(5, "now"), (4 * 60, "4m"), (3 * 3600, "3h"), (2 * DAY, "2d"), (13 * DAY, "13d"), (14 * DAY, "2w"), (59 * DAY, "8w"),
     (60 * DAY, "2mo"), (364 * DAY, "12mo"), (365 * DAY, "1y"), (800 * DAY, "2y")],
)  # fmt: skip
def test_ago_picks_the_unit_that_fits_four_characters(proj, seconds, text):
    assert proj._ago(NOW - seconds, NOW) == text


def test_ago_of_nothing_and_of_the_future(proj):
    assert proj._ago(None, NOW) == "—"
    assert proj._ago(NOW + 99, NOW) == "now"  # a clock a little ahead is not "in 99 seconds"


# the task counts

LIST = """\
# Current

- [-] one in progress
  - [ ] a subtask is part of its parent
- [b] one blocked
- [ ] open a
- [ ] open b
- [x] done
- [f] dropped

# Backlog

- [ ] open c
- [m] moved

# Fri 27 Nov 2026 13:30:11 GMT

- [-] copy of an old in-progress task
- [ ] copy of an old open task
"""


def test_task_counts_read_the_live_list_only(proj, tmp_path):
    (tmp_path / "Harbor" / "TODO.md").write_text(LIST)
    assert proj._task_counts(tmp_path / "Harbor") == proj.Counts(doing=1, blocked=1, todo=3)  # no snapshot copies, no subtask


def test_task_counts_without_a_list_or_with_one_that_cannot_be_read(proj, tmp_path):
    assert proj._task_counts(tmp_path / "Harbor") is None
    (tmp_path / "Aurelian" / "TODO.md").write_bytes(b"# Current\n\n- [ ] caf\xe9\n")  # not UTF-8: s.todo raises on it
    assert proj._task_counts(tmp_path / "Aurelian") is None  # a blank cell, not a dead picker


def test_task_counts_count_the_files_waiting_in_the_inbox_and_not_the_half_written_ones(proj, tmp_path):
    harbor = tmp_path / "Harbor"
    (harbor / "TODO.md").write_text(LIST)
    assert proj._task_counts(harbor).waiting == 0  # no todo.d/ at all
    (harbor / "todo.d").mkdir()
    for name in ("Backlog-aaa.md", "Current-bbb.md", "Backlog-ccc.md.tmp"):
        (harbor / "todo.d" / name).write_text("- [ ] queued\n")
    assert proj._task_counts(harbor).waiting == 2  # the files the preview counts too: `*.md` only


# the tasks done this week: a [x] line has no date, so it is the [x] tasks now minus those in the last commit before Monday
# (NOW is Friday 2026-11-27, the week starts Monday the 23rd)

BEFORE_MONDAY, THIS_WEEK = "2026-11-18", "2026-11-25"


def _commit_list(repo, day, text):
    (repo / "TODO.md").write_text(text)
    _git(repo, "add", "TODO.md")
    _git(repo, "commit", "-q", "-m", f"list {day}", when=day)


def _done(proj, repo):
    return proj._task_counts(repo, NOW).done_week


def test_done_this_week_counts_the_tasks_that_turned_done_since_monday(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n- [-] b\n- [ ] c\n- [x] old\n")
    assert _done(proj, repo) == 0
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [-] b\n- [ ] c\n- [x] a\n- [x] old\n")
    assert _done(proj, repo) == 1  # `a`; `old` was done before Monday
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [ ] c\n- [x] a\n- [x] b\n- [x] old\n")
    assert _done(proj, repo) == 2


def test_done_this_week_counts_what_is_not_committed_yet(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n")
    (repo / "TODO.md").write_text("# Current\n\n- [x] a\n")  # `s.todo done` a minute ago, the auto-commit has not run
    assert _done(proj, repo) == 1


def test_done_this_week_does_not_move_when_a_task_is_archived_below_the_list(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n- [x] old\n")
    # `,mtt` archived on Wednesday: both [x] left the list for a dated section; only `a` was finished this week
    _commit_list(repo, THIS_WEEK, "# Current\n\n# Backlog\n\n# Wed 25 Nov 2026\n\n- [x] a\n- [x] old\n")
    assert _done(proj, repo) == 1


def test_done_this_week_counts_a_task_worded_the_same_that_is_finished_again(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [x] weekly review\n- [ ] weekly review\n")
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [x] weekly review\n- [x] weekly review\n")
    assert _done(proj, repo) == 1


def test_done_this_week_of_a_list_first_committed_this_week_is_all_of_its_done_tasks(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", BEFORE_MONDAY)  # a repository with history, but no TODO.md in it before Monday
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [x] a\n- [x] b\n- [ ] c\n")
    assert _done(proj, repo) == 2


def test_done_this_week_after_a_list_was_deleted_before_monday_starts_from_nothing(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, "2026-11-10", "# Current\n\n- [x] ancient\n")
    _git(repo, "rm", "-q", "TODO.md")
    _git(repo, "commit", "-q", "-m", "gone", when=BEFORE_MONDAY)
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [x] a\n")
    assert _done(proj, repo) == 1


def test_done_this_week_reads_an_old_version_that_is_not_utf8(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    (repo / "TODO.md").write_bytes(b"# Current\n\n- [x] caf\xe9\n")
    _git(repo, "add", "TODO.md")
    _git(repo, "commit", "-q", "-m", "latin-1", when=BEFORE_MONDAY)
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [x] a\n")
    assert _done(proj, repo) == 1  # the old line is replaced text, not a crash; the list the picker reads now is UTF-8


@pytest.mark.parametrize("setup", ["no repository", "no commit at all", "a list git has never seen", "a list that is ignored"])
def test_done_this_week_is_unknown_when_there_is_nothing_to_compare_with(proj, tmp_path, setup):
    harbor = tmp_path / "Harbor"
    if setup != "no repository":
        _repo(harbor, *([] if setup == "no commit at all" else [BEFORE_MONDAY]))
    if setup == "a list that is ignored":
        (harbor / ".gitignore").write_text("TODO.md\n")
        _git(harbor, "add", ".gitignore")
        _git(harbor, "commit", "-q", "-m", "ignore", when=BEFORE_MONDAY)
    (harbor / "TODO.md").write_text("# Current\n\n- [x] done a month ago\n")  # not [x] this week, and no way to know: a blank, not a 1
    counts = proj._task_counts(harbor, NOW)
    assert counts.done_week is None and counts.todo == 0  # the other cells still come from the list


def test_gather_takes_the_week_from_the_clock_it_is_given(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n")
    _commit_list(repo, THIS_WEEK, "# Current\n\n- [x] a\n")
    assert proj._gather(repo, NOW).counts.done_week == 1
    assert proj._gather(repo, NOW + 7 * DAY).counts.done_week == 0  # next week starts with nothing finished yet
    assert [r.counts.done_week for r in proj._gather_all([repo], NOW)] == [1]


# the Monday baseline is kept per project and week, so a reload (a new process each time) skips the two git lookups

MONDAY = "2026-11-23"  # the week NOW is in
DONE_LIST = "# Current\n\n- [x] a\n- [x] old\n"  # `old` was already done at BEFORE_MONDAY, `a` this week: the answer is 1


def _baseline_repo(tmp_path):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n- [x] old\n")
    _commit_list(repo, THIS_WEEK, DONE_LIST)
    return repo


def _spy_git(proj, monkeypatch):
    """The git subcommands `_git_text` is asked to run, in order."""
    calls = []
    real = proj._git_text
    monkeypatch.setattr(proj, "_git_text", lambda path, *args: calls.append(args[0]) or real(path, *args))
    return calls


def test_done_this_week_looks_the_baseline_up_once_a_week_and_then_reads_it_from_a_file(proj, tmp_path, monkeypatch):
    repo = _baseline_repo(tmp_path)
    calls = _spy_git(proj, monkeypatch)
    assert _done(proj, repo) == 1
    assert calls == ["rev-list", "show"]
    kept = json.loads(proj._baseline_file(repo).read_text())
    assert re.fullmatch(r"[0-9a-f]{40}", kept.pop("rev"))  # the commit it was read from, for whoever opens the file
    assert kept == {"path": str(repo), "monday": MONDAY, "done": {"old": 1}}
    calls.clear()
    assert _done(proj, repo) == 1
    assert calls == []  # no git at all on the second reload
    (repo / "TODO.md").write_text(DONE_LIST + "- [x] b\n")  # the working-tree side is read every time: a task finished a second ago counts
    assert _done(proj, repo) == 2
    assert calls == []


def test_done_this_week_looks_the_baseline_up_again_in_a_new_week(proj, tmp_path, monkeypatch):
    repo = _baseline_repo(tmp_path)
    assert _done(proj, repo) == 1
    calls = _spy_git(proj, monkeypatch)
    assert proj._task_counts(repo, NOW + 7 * DAY).done_week == 0  # next Monday's baseline is the Wednesday commit: both [x] were there
    assert calls == ["rev-list", "show"]  # last week's file was not used
    assert json.loads(proj._baseline_file(repo).read_text())["monday"] == "2026-11-30"  # and the file moved on to the new week
    calls.clear()
    assert _done(proj, repo) == 1  # going back a week looks it up again (a clock set back, as a test does; a picker never)
    assert calls == ["rev-list", "show"]


def test_done_this_week_does_not_keep_what_depends_on_what_git_tracks_now(proj, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "Harbor", BEFORE_MONDAY)  # history, but no TODO.md in it before Monday
    (repo / "TODO.md").write_text("# Current\n\n- [x] a\n- [x] b\n")  # not tracked yet: unknown, a blank cell
    assert _done(proj, repo) is None
    assert not proj.BASELINE_CACHE.exists()
    _git(repo, "add", "TODO.md")  # `git add` on Wednesday: the blank cell must turn into a number at the next reload
    _git(repo, "commit", "-q", "-m", "list", when=THIS_WEEK)
    calls = _spy_git(proj, monkeypatch)
    assert _done(proj, repo) == 2  # a list first committed this week has an empty baseline
    assert calls == ["rev-list", "show", "ls-files"]  # and it is looked up each time, so nothing was written
    assert not proj.BASELINE_CACHE.exists()


def test_done_this_week_uses_a_cached_baseline_that_is_valid(proj, tmp_path):
    repo = _baseline_repo(tmp_path)
    proj._write_baseline(repo, date(2026, 11, 23), "abc", Counter({"a": 1, "old": 1}))  # not what git would say: the file wins
    assert _done(proj, repo) == 0


def test_done_this_week_keeps_a_baseline_with_nothing_done_in_it(proj, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "Harbor")
    _commit_list(repo, BEFORE_MONDAY, "# Current\n\n- [-] a\n- [ ] b\n")  # no [x]: the baseline is empty, and an empty one is still a hit
    (repo / "TODO.md").write_text("# Current\n\n- [x] a\n- [ ] b\n")
    assert _done(proj, repo) == 1
    assert json.loads(proj._baseline_file(repo).read_text())["done"] == {}
    calls = _spy_git(proj, monkeypatch)
    assert _done(proj, repo) == 1
    assert calls == []


@pytest.mark.parametrize(
    "content",
    [
        b"", b"not json", b"[]", b'"done"', b"{}",
        {"monday": MONDAY, "done": {"a": 1, "old": 1}},  # no path
        {"path": "{path}", "done": {"a": 1, "old": 1}},  # no week
        {"path": "{path}", "monday": MONDAY},  # no baseline
        {"path": "/somewhere/else/Harbor", "monday": MONDAY, "done": {"a": 1, "old": 1}},  # another folder's file
        {"path": "{path}", "monday": "2026-11-16", "done": {"a": 1, "old": 1}},  # last week's
        {"path": "{path}", "monday": MONDAY, "done": [["a", 1], ["old", 1]]},
        {"path": "{path}", "monday": MONDAY, "done": {"a": 1, "old": 1, "b": 0}},
        {"path": "{path}", "monday": MONDAY, "done": {"a": 1, "old": 1, "b": -1}},
        {"path": "{path}", "monday": MONDAY, "done": {"a": 1, "old": 1, "b": "x"}},
        {"path": "{path}", "monday": MONDAY, "done": {"a": 1, "old": 1, "b": True}},
        {"path": "{path}", "monday": MONDAY, "done": {"a": 1, "old": 1, "b": 1.5}},
    ],
)  # fmt: skip
def test_done_this_week_ignores_a_cache_file_that_is_not_right_and_writes_a_good_one(proj, tmp_path, content):
    repo = _baseline_repo(tmp_path)
    if isinstance(content, dict):  # each would make the answer 0 if it were believed: the real one is 1
        content = json.dumps(content).replace("{path}", str(repo)).encode()
    proj._baseline_file(repo).parent.mkdir(parents=True)
    proj._baseline_file(repo).write_bytes(content)
    assert _done(proj, repo) == 1
    assert json.loads(proj._baseline_file(repo).read_text())["done"] == {"old": 1}


def test_done_this_week_still_answers_when_the_cache_cannot_be_written(proj, tmp_path, monkeypatch):
    repo = _baseline_repo(tmp_path)
    blocker = tmp_path.parent / f"{tmp_path.name}-a-file"
    blocker.write_text("")
    monkeypatch.setattr(proj, "BASELINE_CACHE", blocker / "done-baseline")  # a folder cannot be made under a file
    assert _done(proj, repo) == 1
    assert _done(proj, repo) == 1  # looked up again, no harm done


def test_baselines_are_one_file_per_project_and_no_temp_file_stays(proj, tmp_path):
    first, second = _baseline_repo(tmp_path), _repo(tmp_path / "Aurelian")
    _commit_list(second, BEFORE_MONDAY, "# Current\n\n- [x] z\n")
    assert [r.counts.done_week for r in proj._gather_all([first, second], NOW)] == [1, 0]  # the threads of one picker
    assert sorted(f.name for f in proj.BASELINE_CACHE.iterdir()) == sorted(proj._baseline_file(p).name for p in (first, second))


# the activity signals


def test_commit_times_are_every_commit_newest_first(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-01", "2026-11-20", "2026-11-10")
    times = proj._commit_times(repo)
    assert [datetime.fromtimestamp(t).date().isoformat() for t in times] == ["2026-11-20", "2026-11-10", "2026-11-01"]


def test_commit_times_without_a_repository_or_a_commit(proj, tmp_path):
    assert proj._commit_times(tmp_path / "Harbor") == []
    _git(tmp_path / "Aurelian", "init", "-q")
    assert proj._commit_times(tmp_path / "Aurelian") == []


def test_session_folder_is_the_path_with_every_non_alphanumeric_as_a_dash(proj):
    folder = proj._session_dir(proj.Path("/home/jane.doe/Documents/Projects/Ops_notes"))
    assert folder == proj.CLAUDE_PROJECTS / "-home-jane-doe-Documents-Projects-Ops-notes"


def test_session_times_count_only_the_logs_directly_in_the_projects_own_folder(proj, tmp_path):
    own = proj._session_dir(tmp_path / "Harbor")
    sibling = proj._session_dir(tmp_path / "Harbor") .with_name(own.name + "-docs")  # a session run in Harbor/docs
    for folder, logs in ((own, ["a.jsonl", "b.jsonl", "notes.txt"]), (sibling, ["c.jsonl"])):
        folder.mkdir(parents=True)
        for log in logs:
            (folder / log).write_text("{}")
    (own / "a.jsonl").parent.joinpath("sub").mkdir()
    (own / "sub" / "d.jsonl").write_text("{}")
    _set_time(own / "a.jsonl", NOW - DAY)
    _set_time(own / "b.jsonl", NOW - 2 * DAY)
    assert sorted(proj._session_times(tmp_path / "Harbor")) == [NOW - 2 * DAY, NOW - DAY]
    assert proj._session_times(tmp_path / "Aurelian") == []  # no folder at all


def test_gather_merges_commits_and_sessions_and_falls_back_to_the_todo_for_last(proj, tmp_path):
    _repo(tmp_path / "Harbor", "2026-11-01")
    sessions = proj._session_dir(tmp_path / "Harbor")
    sessions.mkdir(parents=True)
    (sessions / "s.jsonl").write_text("{}")
    _set_time(sessions / "s.jsonl", NOW)
    row = proj._gather(tmp_path / "Harbor")
    assert (row.name, row.git, len(row.times)) == ("Harbor", proj.Git("clean"), 2)
    assert row.times[0] == NOW and row.last >= NOW  # newest first
    (tmp_path / "Aurelian" / "TODO.md").write_text(LIST)
    _set_time(tmp_path / "Aurelian" / "TODO.md", NOW - 3 * DAY)
    row = proj._gather(tmp_path / "Aurelian")  # no repository, no session: the list's own mtime is all there is
    assert (row.times, row.last, row.git) == ((), NOW - 3 * DAY, proj.Git("no git"))
    assert proj._gather(tmp_path / "TOMLConfig").last is None


def test_gather_all_keeps_the_order_of_the_paths(proj, tmp_path):
    paths = [tmp_path / n for n in ("TOMLConfig", "Aurelian", "Harbor")]
    assert [r.name for r in proj._gather_all(paths)] == ["TOMLConfig", "Aurelian", "Harbor"]


# the activity bar and the heat map

D = date  # the bar counts days: a Counter of the days that had activity


def test_activity_bar_height_is_the_active_days_of_the_week(proj):
    days = Counter({D(2026, 11, 10): 9, D(2026, 11, 11): 1, D(2026, 11, 23): 1, D(2026, 11, 24): 1, D(2026, 11, 25): 4})
    # weeks of Nov 9 (two active days), Nov 16 (none) and this one (three)
    assert proj._activity_bar(days, TODAY, weeks=3) == "▃·▄"


def test_activity_bar_is_a_full_block_for_a_week_of_seven_active_days_and_dots_for_nothing(proj):
    week = Counter({D(2026, 11, 16) + (D(2026, 11, 17) - D(2026, 11, 16)) * i: 1 for i in range(7)})
    assert proj._activity_bar(week, TODAY, weeks=2) == "█·"
    assert proj._activity_bar(Counter(), TODAY) == "·" * proj.BAR_WEEKS


def test_activity_bar_colour_changes_the_codes_and_not_the_glyphs(proj):
    days = Counter({D(2026, 11, 24): 1})
    painted = proj._activity_bar(days, TODAY, weeks=3, color=True)
    assert "\033[" in painted and ESC.sub("", painted) == proj._activity_bar(days, TODAY, weeks=3)


def test_heat_levels_are_the_projects_own_quartiles(proj):
    scale = proj._heat_scale([0, 1, 1, 1, 1, 40])  # forty commits one day, one on four others
    assert scale == [1, 1, 1, 1, 40]
    assert [proj._heat_level(c, scale) for c in (0, 1, 40)] == [0, 1, 4]  # the busiest day is always the top shade
    assert proj._heat_scale([0, 0]) == [] and proj._heat_level(0, []) == 0
    spread = proj._heat_scale(range(1, 9))
    assert [proj._heat_level(c, spread) for c in range(1, 9)] == [1, 1, 2, 2, 3, 3, 4, 4]  # quartiles of the busy days
    assert [proj._heat_level(2, proj._heat_scale([2, 2, 2]))] == [1]  # the same count every day: all the lowest shade


def test_month_labels_start_a_label_where_the_month_changes(proj):
    assert proj._month_labels(D(2026, 11, 2), 4) == [(0, "Nov")]
    # Sep 28 and Oct 5 are a week apart: the first label would be hidden by the second, so it goes
    assert proj._month_labels(D(2026, 9, 28), 8) == [(1, "Oct"), (5, "Nov")]


def test_heatmap_has_a_ruler_seven_weekday_rows_and_a_legend_and_leaves_the_future_blank(proj):
    lines = proj._heatmap(Counter({D(2026, 11, 3): 2}), TODAY, weeks=4)
    assert len(lines) == 9
    assert lines[0] == "    Nov"
    assert lines[1] == "Mon ■ ■ ■ ■"
    assert lines[3].startswith("Wed ") and lines[5].startswith("Fri ") and lines[2].startswith("    ")
    assert lines[6] == lines[7] == "    ■ ■ ■"  # Saturday and Sunday of this week have not happened yet
    assert lines[8] == "    less ■ ■ ■ ■ ■ more"


def test_heatmap_shades_a_busy_day_and_an_empty_one_differently(proj):
    days = Counter({D(2026, 11, 3): 1, D(2026, 11, 4): 1, D(2026, 11, 5): 1, D(2026, 11, 10): 30})  # one 30-commit day
    lines = proj._heatmap(days, TODAY, weeks=4, color=True)
    tuesday = lines[2]  # Nov 3 (a quiet day) then Nov 10 (the busy one), then two empty days
    assert re.findall(r"38;5;(\d+)m■", tuesday) == ["22", "40", "238", "238"]
    assert "38;5;238m■" in lines[1]  # Monday Nov 2, empty
    assert ESC.sub("", tuesday) == "    ■ ■ ■ ■"


# the picker's lines


def _rows(proj):
    return [
        proj.Row("Aurelian", proj.Counts(1, 2, 36, 2, 5), proj.Git("dirty", 3, 2), (NOW - 3600,), NOW - 3600),  # 2 waiting, 5 done this week
        proj.Row("ante-meridian-calendars", None, proj.Git("no git"), (), None),
        proj.Row("Harbor", proj.Counts(0, 0, 4), proj.Git("clean"), (NOW - 20 * DAY,), NOW - 20 * DAY),
    ]


def test_picker_lines_are_two_header_lines_then_new_project_then_one_line_per_project(proj):
    lines = proj._picker_lines(_rows(proj), NOW)
    assert lines[0].startswith("sorted by name, A-Z") and "←/→: column" in lines[0] and "Tab: reverse" in lines[0]  # the order, and its keys
    assert lines[1].split()[:7] == ["NAME", "DOING", "BLOCKED", "OPEN", "DONE/WK", "ACTIVITY", "(16w)"]
    assert lines[2] == proj.NEW_PROJECT_SENTINEL
    # A-Z as the picker always listed them: capitals before lowercase, whatever order the rows came in
    assert [proj._picked_name(line) for line in lines[2:]] == [proj.NEW_PROJECT_SENTINEL, "Aurelian", "Harbor", "ante-meridian-calendars"]


def test_picker_line_shows_counts_activity_age_and_git(proj):
    aurelian, harbor, ante = proj._picker_lines(_rows(proj), NOW)[3:]
    assert aurelian.split() == ["Aurelian", "1", "2", "36", "+2", "5", proj._activity_bar(Counter({D(2026, 11, 27): 1}), TODAY), "1h", "3", "dirty", "↑2"]
    assert ante.split() == ["ante-meridian-calendars", "·", "·", "·", "·", "·" * proj.BAR_WEEKS, "—", "no", "git"]  # no list, no activity
    assert harbor.split()[1:5] == ["·", "·", "4", "·"] and "dirty" not in harbor  # zero is a dot, a clean repository says nothing


def test_open_cell_adds_the_files_waiting_in_the_inbox_after_the_open_tasks(proj):
    head, _, aurelian, harbor, _ = proj._picker_lines(_rows(proj), NOW)[1:]  # header, `+ New project`, then A-Z: Aurelian, Harbor, ante-...
    assert "36 +2" in aurelian and "+" not in harbor  # a single space: two would end the name's fzf field
    assert aurelian[head.index("DONE/WK") + 6] == "5"  # the next column stays under its header, the row with no file waiting included


def test_open_cell_with_nothing_open_but_a_file_waiting_still_shows_it(proj):
    row = proj.Row("Harbor", proj.Counts(0, 0, 0, 3), proj.Git("clean"), (), None)
    assert proj._picker_lines([row], NOW)[3].split()[:5] == ["Harbor", "·", "·", "·", "+3"]


def test_without_a_waiting_file_in_any_row_the_open_field_is_as_narrow_as_it_was(proj):
    rows = [proj.Row("Harbor", proj.Counts(1, 0, 4), proj.Git("clean"), (), None)]
    lines = proj._picker_lines(rows, NOW)
    assert "OPEN  DONE/WK  ACTIVITY" in lines[1]  # no spare room kept for a "+N"
    assert "   4" + " " * 8 + "·" in lines[3]  # the open field of 4, the gap of 2, the done field of 7


def test_done_cell_is_a_dim_dot_for_zero_and_for_unknown_and_green_otherwise(proj):
    rows = [
        proj.Row("a", proj.Counts(0, 0, 0, 0, 0), proj.Git("clean"), (), None),
        proj.Row("b", proj.Counts(0, 0, 0, 0, None), proj.Git("clean"), (), None),
        proj.Row("c", proj.Counts(0, 0, 0, 0, 12), proj.Git("clean"), (), None),
    ]
    a, b, c = proj._picker_lines(rows, NOW, color=True)[3:]
    assert "\033[2m      ·\033[0m" in a and "\033[2m      ·\033[0m" in b and "\033[32m     12\033[0m" in c


@pytest.mark.parametrize(
    "git, text",
    [
        (("clean",), ""),
        (("dirty", 1), "1 dirty"),
        (("dirty", 12, 3), "12 dirty ↑3"),
        (("clean", 0, 2), "↑2"),  # nothing to commit but not pushed: still needs attention
        (("no git",), "no git"),
        (("git error",), "git error"),
    ],
)  # fmt: skip
def test_git_cell_says_changed_files_then_unpushed_commits(proj, git, text):
    cell = proj._git_cell(proj.Git(*git), False)
    assert cell == text and "  " not in cell  # two spaces would end the name's fzf field
    assert ESC.sub("", proj._git_cell(proj.Git(*git), True)) == text


def test_picker_columns_line_up_whatever_the_name_length(proj):
    lines = proj._picker_lines(_rows(proj), NOW)
    glyphs = f"[{proj.BAR_GLYPHS}]{{{proj.BAR_WEEKS}}}"  # the bar is the one run of 16 activity glyphs in a line
    found = [re.search(glyphs, line) for line in lines[3:]]
    assert all(found)
    starts = {m.start() for m in found if m}
    assert starts == {lines[1].index("ACTIVITY")}  # one column, under its header, for a 8-letter and a 23-letter name


def test_picker_lines_with_colour_are_the_same_text(proj):
    plain = proj._picker_lines(_rows(proj), NOW)
    painted = proj._picker_lines(_rows(proj), NOW, color=True)
    assert any("\033[" in line for line in painted)
    assert [ESC.sub("", line) for line in painted] == plain
    assert [proj._picked_name(line) for line in painted[1:]] == [proj._picked_name(line) for line in plain[1:]]


def test_picker_has_no_alias_column(proj):
    lines = proj._picker_lines(_rows(proj), NOW)
    assert lines[1].split()[:2] == ["NAME", "DOING"] and "ALIAS" not in lines[1]


def test_picker_menu_shows_no_alias_even_for_a_project_that_has_one(proj, tmp_path):
    _alias(tmp_path / "Harbor", "aliases: HL")  # `proj open HL` still works (the tests above); the picker no longer lists it
    menu = proj._picker_menu("name", NOW, False)
    assert menu[1].split()[:2] == ["NAME", "DOING"] and not any("HL" in line.split() for line in menu)
    assert {proj._picked_name(line): re.split(r"  +", line)[1] for line in menu[3:]} == {
        "Aurelian": "·", "Harbor": "·", "TOMLConfig": "·", "ante-meridian-calendars": "·",
    }  # fmt: skip  (field 2 is DOING: a dim dot when nothing is in progress)


def test_picked_name_ends_at_the_first_run_of_two_spaces(proj):
    assert proj._picked_name("Aurelian     1     2   36  ▃▄  1h  dirty\n") == "Aurelian"
    assert proj._picked_name("\033[1mAurelian\033[0m   \033[33m 1\033[0m") == "Aurelian"
    assert proj._picked_name("+ New project") == "+ New project"
    assert proj._picked_name("") == ""


# the picker's order: Right and Left walk the columns, Tab reverses the one in use, the choice is saved


def _order_rows(proj):
    """Five projects that each rank differently on every sort, handed over in reverse A-Z so the input order proves nothing."""
    day = lambda back: NOW - back * DAY
    rows = [
        proj.Row("alpha", proj.Counts(0, 0, 9, 0, 4), proj.Git("clean"), (day(1), day(2), day(3)), day(1)),  # 3 active days, 4 done
        proj.Row("bravo", proj.Counts(3, 1, 2, 0, 0), proj.Git("dirty", 5), (day(10),) * 40, day(10)),  # 40 commits, all one day; none done
        proj.Row("charlie", None, proj.Git("no git"), (), None),  # no TODO.md, no activity, no repository
        proj.Row("delta", proj.Counts(3, 0, 20, 0, 7), proj.Git("clean", 0, 2), (day(5), day(6)), day(5)),  # 2 active days, 2 to push, 7 done
        proj.Row("echo", proj.Counts(1, 3, 0, 11, None), proj.Git("git error"), (), day(100)),  # only its TODO.md has a date; 11 waiting, done unknown
    ]  # fmt: skip
    return rows[::-1]


@pytest.mark.parametrize(
    "key, expected",
    [
        ("name", "alpha bravo charlie delta echo"),
        ("last", "alpha delta bravo echo charlie"),  # newest first; no date at all goes last
        ("activity", "alpha delta bravo charlie echo"),  # days with activity, not commits: bravo's 40 are one day
        ("doing", "bravo delta echo alpha charlie"),  # bravo and delta tie at 3 and go A-Z; no list goes last
        ("blocked", "echo bravo alpha delta charlie"),
        ("open", "delta echo alpha bravo charlie"),  # echo has none open but 11 waiting in todo.d/: 11 beats alpha's 9
        ("done", "delta alpha bravo charlie echo"),  # zero is ranked, unknown (echo's None) and no list go after it, A-Z
        ("git", "bravo delta echo charlie alpha"),  # most changed files, then ahead, then error, no repository, clean
    ],
)  # fmt: skip
def test_each_picker_sort_puts_the_best_first_and_what_cannot_be_ranked_last(proj, key, expected):
    assert [r.name for r in proj._sort_rows(_order_rows(proj), key, NOW)] == expected.split()
    assert [r.name for r in proj._sort_rows(_order_rows(proj), key, NOW, reverse=False)] == expected.split()


@pytest.mark.parametrize(
    "key, expected",
    [
        ("name", "echo delta charlie bravo alpha"),  # Z-A: the one key with nothing that cannot be ranked
        ("last", "echo bravo delta alpha charlie"),  # oldest first; no date at all still goes last
        ("activity", "charlie echo bravo delta alpha"),  # fewest active days first; all of them can be ranked, a zero is a rank
        ("doing", "alpha echo bravo delta charlie"),  # fewest first; bravo and delta still tie and go A-Z; no list still goes last
        ("blocked", "alpha delta bravo echo charlie"),
        ("open", "bravo alpha echo delta charlie"),
        ("done", "bravo alpha delta charlie echo"),  # fewest first (bravo's 0); unknown (echo's None) and no list stay after it, A-Z
        ("git", "alpha charlie echo delta bravo"),  # clean first, then no repository, error, then the fewest changed files
    ],
)  # fmt: skip
def test_reversing_a_sort_turns_the_ranteng_round_and_keeps_what_cannot_be_ranked_last_and_ties_a_to_z(proj, key, expected):
    assert [r.name for r in proj._sort_rows(_order_rows(proj), key, NOW, reverse=True)] == expected.split()


def test_every_sort_has_a_label_in_each_direction_and_the_picker_keeps_new_project_on_top_in_each(proj):
    assert list(proj.PICKER_SORTS_REVERSED) == list(proj.PICKER_SORTS)  # one reversed label for every key
    for reverse, labels in ((False, proj.PICKER_SORTS), (True, proj.PICKER_SORTS_REVERSED)):
        for key, label in labels.items():
            lines = proj._picker_lines(_order_rows(proj), NOW, sort=key, reverse=reverse)
            assert lines[0].startswith(f"sorted by {label}") and lines[2] == proj.NEW_PROJECT_SENTINEL
            assert sorted(proj._picked_name(line) for line in lines[3:]) == ["alpha", "bravo", "charlie", "delta", "echo"]
    assert next(iter(proj.PICKER_SORTS)) == proj.DEFAULT_PICKER_SORT == "name"  # A-Z first, as it was before there was a choice
    assert proj.PICKER_SORTS["name"] == "name, A-Z" and proj.PICKER_SORTS_REVERSED["name"] == "name, Z-A"


def test_the_picker_lists_the_rows_in_the_reversed_order_it_says(proj):
    lines = proj._picker_lines(_order_rows(proj), NOW, sort="last", reverse=True)
    assert lines[0].startswith("sorted by last activity, oldest first")
    assert [proj._picked_name(line) for line in lines[3:]] == "echo bravo delta alpha charlie".split()


def test_the_sorted_columns_title_is_the_bold_one_and_the_others_are_dim(proj):
    titles = {"name": "NAME", "doing": "DOING", "blocked": "BLOCKED", "open": "OPEN", "done": "DONE/WK", "activity": "ACTIVITY (16w)", "last": "LAST", "git": "GIT"}
    assert list(titles) == list(proj.PICKER_SORTS)  # the columns on screen, left to right, are the cycle
    for key, title in titles.items():
        head = proj._picker_lines(_order_rows(proj), NOW, color=True, sort=key)[1]
        bold = re.findall(r"\033\[1m([^\033]*)\033\[0m", head)
        assert [b.strip() for b in bold] == [title]  # exactly one bold title, the sorted column's
        assert len(re.findall(r"\033\[2m", head)) == len(titles) - 1  # and the other seven dim
        plain = ESC.sub("", head)
        assert plain == ESC.sub("", proj._picker_lines(_order_rows(proj), NOW, sort="name")[1])  # the same text and widths, whatever the sort
        places = [plain.index(t) for t in titles.values()]
        assert places == sorted(places)  # left to right in the order of the cycle


def test_without_colour_no_title_is_marked_and_the_status_line_still_says_the_order(proj):
    lines = proj._picker_lines(_order_rows(proj), NOW, sort="open", reverse=True)
    assert "\033" not in "".join(lines) and lines[0].startswith("sorted by fewest open tasks")


def test_activity_sort_ranks_the_same_days_the_bar_draws(proj):
    rows = _order_rows(proj)
    today = TODAY
    for row in rows:
        heights = proj._week_heights(proj._day_counts(row.times), today, proj.BAR_WEEKS)
        bar = proj._activity_bar(proj._day_counts(row.times), today)
        assert [proj.BAR_GLYPHS[h] for h in heights] == list(bar)  # one definition of the heights, for the glyphs and the sort


def test_picker_sort_is_name_until_one_is_saved(proj):
    assert proj._read_picker_sort() == "name"


def test_a_saved_picker_sort_is_read_back_and_written_through_a_rename(proj):
    proj._save_picker_sort("last")
    assert proj._read_picker_sort() == "last"
    assert json.loads(proj.PICKER_PREFS.read_text()) == {"sort": "last", "reverse": {}}
    assert [p.name for p in proj.PICKER_PREFS.parent.iterdir()] == ["picker.json"]  # no temp file left behind
    proj._save_picker_sort("git")
    assert proj._read_picker_sort() == "git"


def test_saving_the_sort_keeps_the_direction_each_key_was_left_in(proj):
    proj._save_picker_prefs("open", {"open": True, "last": False})
    proj._save_picker_sort("git")
    assert proj._read_picker_prefs() == ("git", {"open": True, "last": False})
    assert json.loads(proj.PICKER_PREFS.read_text()) == {"sort": "git", "reverse": {"open": True, "last": False}}


@pytest.mark.parametrize("content", [b"", b"not json", b'["last"]', b'"last"', b'{"other": 1}', b'{"sort": "nonsense"}', b'{"sort": ["last"]}', b'{"sort": null}', b"\xff\xfe"])
def test_a_missing_or_broken_picker_preference_means_a_to_z_and_never_an_error(proj, content):
    proj.PICKER_PREFS.parent.mkdir(parents=True)
    proj.PICKER_PREFS.write_bytes(content)
    assert proj._read_picker_sort() == "name" and proj._read_picker_prefs() == ("name", {})


@pytest.mark.parametrize(
    "content, expected",
    [
        (b'{"sort": "open"}', ("open", {})),  # a file written before the directions: the key, in its own direction
        (b'{"sort": "open", "reverse": {"open": true}}', ("open", {"open": True})),
        (b'{"sort": "open", "reverse": {"open": false, "git": true}}', ("open", {"open": False, "git": True})),
        (b'{"sort": "open", "reverse": "yes"}', ("open", {})),  # a bad "reverse" never costs the saved key ...
        (b'{"sort": "open", "reverse": ["open"]}', ("open", {})),
        (b'{"sort": "open", "reverse": null}', ("open", {})),
        (b'{"sort": "open", "reverse": {"open": 1, "git": "true", "last": null, "nonsense": true, "name": true}}', ("open", {"name": True})),
        (b'{"reverse": {"last": true}}', ("name", {"last": True})),  # ... and a bad key never costs the directions
        (b'{"sort": "nonsense", "reverse": {"last": true}}', ("name", {"last": True})),
    ],
)  # fmt: skip
def test_a_picker_preference_keeps_what_is_good_in_it_and_drops_the_rest(proj, content, expected):
    proj.PICKER_PREFS.parent.mkdir(parents=True)
    proj.PICKER_PREFS.write_bytes(content)
    assert proj._read_picker_prefs() == expected


def test_the_arrows_walk_the_columns_in_order_and_wrap_round_both_ways(proj):
    keys = list(proj.PICKER_SORTS)
    assert proj._cycled_sort("name", 1) == keys[1] and proj._cycled_sort(keys[-1], 1) == "name"
    assert proj._cycled_sort("name", -1) == keys[-1] and proj._cycled_sort(keys[1], -1) == "name"
    assert keys == ["name", "doing", "blocked", "open", "done", "activity", "last", "git"]  # the columns, left to right
    seen, key = [], "name"
    for _ in keys:
        key = proj._cycled_sort(key, 1)
        seen.append(key)
    assert key == "name" and sorted(seen) == sorted(keys)  # one lap visits every sort once and ends where it began


def _picker_list(proj, *args):
    from click.testing import CliRunner

    return CliRunner().invoke(proj.cli, ["picker-list", *args])


def test_picker_list_prints_the_saved_order_and_saves_nothing_of_its_own(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    result = _picker_list(proj)
    assert result.exit_code == 0 and result.output.startswith("sorted by name, A-Z") and not proj.PICKER_PREFS.exists()
    proj._save_picker_sort("git")
    assert _picker_list(proj).output.startswith("sorted by most changes to commit or push")


def test_picker_list_cycle_moves_the_saved_order_one_step_and_prints_it(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    result = _picker_list(proj, "--cycle", "next")
    assert result.output.startswith("sorted by most tasks in progress") and proj._read_picker_sort() == "doing"
    assert _picker_list(proj, "--cycle", "prev").output.startswith("sorted by name, A-Z") and proj._read_picker_sort() == "name"
    assert _picker_list(proj, "--cycle", "prev").output.startswith("sorted by most changes") and proj._read_picker_sort() == "git"  # wraps
    assert _picker_list(proj, "--cycle", "sideways").exit_code == 2


def test_picker_list_flip_reverses_the_key_in_use_and_prints_it(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    proj._save_picker_sort("last")
    result = _picker_list(proj, "--flip")
    assert result.output.startswith("sorted by last activity, oldest first") and proj._read_picker_prefs() == ("last", {"last": True})
    assert _picker_list(proj, "--flip").output.startswith("sorted by last activity, newest first")  # and back
    assert proj._read_picker_prefs() == ("last", {"last": False})


def test_each_key_remembers_the_direction_it_was_left_in(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    _picker_list(proj, "--cycle", "next")  # doing
    _picker_list(proj, "--flip")  # fewest tasks in progress
    assert _picker_list(proj, "--cycle", "next").output.startswith("sorted by most blocked tasks")  # blocked was never touched
    assert _picker_list(proj, "--cycle", "prev").output.startswith("sorted by fewest tasks in progress")  # doing is as it was left
    _picker_list(proj, "--cycle", "prev")  # name
    _picker_list(proj, "--flip")  # Z-A
    assert proj._read_picker_prefs() == ("name", {"doing": True, "name": True})
    assert proj._picker_menu("doing", NOW, False, True)[0].startswith("sorted by fewest tasks in progress")
    assert _picker_list(proj).output.startswith("sorted by name, Z-A")  # a reload with no key press reads the same direction back


def test_picker_list_cycle_and_flip_together_flip_the_key_it_moved_to(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    assert _picker_list(proj, "--cycle", "next", "--flip").output.startswith("sorted by fewest tasks in progress")
    assert proj._read_picker_prefs() == ("doing", {"doing": True})


def test_picker_list_lists_the_projects_in_the_direction_it_says(proj, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    forward = [proj._picked_name(line) for line in _picker_list(proj).output.splitlines()[3:]]
    backward = [proj._picked_name(line) for line in _picker_list(proj, "--flip").output.splitlines()[3:]]
    assert forward == proj._project_names() and backward == forward[::-1]  # name: A-Z, then Z-A


def test_picker_list_saves_the_key_press_before_the_slow_gather(proj, monkeypatch):
    seen = []
    monkeypatch.setattr(proj, "_gather_all", lambda paths, now=None: seen.append(proj._read_picker_prefs()) or [])  # fzf may kill it in here
    _picker_list(proj, "--cycle", "next")
    _picker_list(proj, "--flip")
    assert seen == [("doing", {}), ("doing", {"doing": True})]


def test_picker_list_keeps_its_colour_when_piped_because_fzf_reads_it_as_a_pipe(proj, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("PTODO_COLOR", raising=False)
    assert "\033[" in _picker_list(proj, "--cycle", "next").output
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\033[" not in _picker_list(proj, "--cycle", "next").output


def test_picker_list_is_a_hidden_command(proj):
    from click.testing import CliRunner

    assert "picker-list" not in CliRunner().invoke(proj.cli, ["--help"]).output


def test_fzf_binds_the_arrows_to_the_key_and_tab_to_the_direction_and_ranks_equal_matches_by_the_list_order(proj, fzf, tmp_path):
    _pick(proj, tmp_path)
    binds = [c for c in fzf.cmd if c.startswith("--bind=")]
    assert binds == [  # by path, like the preview
        f"--bind=right:reload({SCRIPT_PATH} picker-list --cycle next)+first",
        f"--bind=left:reload({SCRIPT_PATH} picker-list --cycle prev)+first",
        f"--bind=tab:reload({SCRIPT_PATH} picker-list --flip)+first",
        f"--bind=btab:reload({SCRIPT_PATH} picker-list --flip)+first",  # Shift-Tab was "previous"; it is Tab's twin now
    ]
    assert "--tiebreak=index" in fzf.cmd


def test_the_picker_opens_in_the_saved_order(proj, fzf, tmp_path):
    proj._save_picker_sort("last")
    (tmp_path / "Harbor" / "TODO.md").write_text(LIST)  # the newest TODO.md: the other projects have nothing to date
    _pick(proj, tmp_path)
    menu = fzf.menu.splitlines()
    assert menu[0].startswith("sorted by last activity") and menu[2] == proj.NEW_PROJECT_SENTINEL
    assert proj._picked_name(menu[3]) == "Harbor"


def test_the_picker_opens_in_the_saved_direction_of_the_saved_key(proj, fzf, tmp_path):
    proj._save_picker_prefs("name", {"name": True, "last": False})
    _pick(proj, tmp_path)
    menu = fzf.menu.splitlines()
    assert menu[0].startswith("sorted by name, Z-A")
    assert [proj._picked_name(line) for line in menu[3:]] == proj._project_names()[::-1]


def test_the_layout_is_measured_on_the_list_and_not_on_the_status_line(proj, fzf, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(proj, "_preview_window", lambda lines, columns: seen.extend(lines) or "down,50%,border-top")
    _pick(proj, tmp_path)
    assert seen and not any(line.startswith("sorted by") for line in seen) and seen[0].startswith("NAME")


# choosing: what `_interactive_pick` asks fzf and what it does with the answer


@pytest.fixture()
def fzf(proj, monkeypatch, tmp_path):
    """Stands in for fzf: records its command and menu, answers with `fzf.reply`. Other commands are recorded too."""
    seen = SimpleNamespace(cmd=None, menu=None, reply="", code=0, error="", others=[])

    def run(cmd, **kwargs):
        if cmd[0] == "fzf":
            seen.cmd, seen.menu = cmd, kwargs["input"]
            return SimpleNamespace(stdout=seen.reply, stderr=seen.error, returncode=seen.code)
        seen.others.append(cmd)
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(proj.subprocess, "run", run)
    monkeypatch.setenv("TN_CD_FILE", str(tmp_path / "cd_file"))
    monkeypatch.setenv("NO_COLOR", "1")
    return seen


def _pick(proj, tmp_path, **kwargs):
    from click.testing import CliRunner

    return CliRunner().invoke(proj.cli, [], **kwargs), tmp_path / "cd_file"


def test_picking_a_decorated_row_opens_that_project(proj, fzf, tmp_path):
    (tmp_path / "Aurelian" / "TODO.md").write_text(LIST)
    fzf.reply = "Aurelian                     1        2    36  ······▅▂▃·▂▄▆▆▆▆   now  dirty\n"
    result, cd_file = _pick(proj, tmp_path)
    assert result.exit_code == 0 and cd_file.read_text() == str(tmp_path / "Aurelian")


def test_picking_new_project_still_prompts_and_scaffolds(proj, fzf, tmp_path):
    fzf.reply = "+ New project\n"
    result, cd_file = _pick(proj, tmp_path, input="Fresh\n")
    assert result.exit_code == 0 and cd_file.read_text() == str(tmp_path / "Fresh")
    assert (tmp_path / "Fresh" / "CLAUDE.md").exists()


def test_the_menu_is_coloured_unless_no_color_is_set(proj, fzf, tmp_path, monkeypatch):
    _pick(proj, tmp_path)
    assert "\033[" not in fzf.menu
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.delenv("PTODO_COLOR", raising=False)
    _pick(proj, tmp_path)
    assert "\033[" in fzf.menu


def test_an_fzf_that_rejects_an_option_is_an_error_and_not_a_silent_cancel(proj, fzf, tmp_path):
    fzf.code, fzf.error = 2, "unknown option: --preview-window=right,50,border-left\n"  # an fzf older than the options
    result, cd_file = _pick(proj, tmp_path)
    assert result.exit_code != 0 and "fzf failed: unknown option" in result.output and not cd_file.exists()
    fzf.code, fzf.error = 130, ""  # Esc / Ctrl-C is still just a cancel
    assert _pick(proj, tmp_path)[0].exit_code == 0


def test_cancelling_the_picker_opens_nothing(proj, fzf, tmp_path):
    result, cd_file = _pick(proj, tmp_path)
    assert result.exit_code == 0 and not cd_file.exists() and fzf.others == []


def test_fzf_gets_the_header_the_name_only_search_and_a_preview_that_does_not_need_the_shell_function(proj, fzf, tmp_path):
    _pick(proj, tmp_path)
    cmd = fzf.cmd
    assert {"--ansi", "--header-lines=2", "--delimiter=  +", "--nth=1"} <= set(cmd)
    preview = next(c for c in cmd if c.startswith("--preview="))
    assert preview == f"--preview={SCRIPT_PATH} preview {{1}}"  # the script by path: `$SHELL -c` has no proj() function
    menu = fzf.menu.splitlines()
    assert menu[0].startswith("sorted by") and menu[1].startswith("NAME") and menu[2] == proj.NEW_PROJECT_SENTINEL
    assert [proj._picked_name(line) for line in menu[3:]] == proj._project_names()  # A-Z while nothing is saved, as before


def test_fzf_searches_the_name_only_even_when_a_project_has_an_alias(proj, fzf, tmp_path):
    _alias(tmp_path / "Harbor", "aliases: HL")
    _pick(proj, tmp_path)
    assert "--nth=1" in fzf.cmd and "--nth=1,2" not in fzf.cmd
    assert fzf.menu.splitlines()[1].split()[:2] == ["NAME", "DOING"]


def test_picking_a_row_of_a_project_that_has_an_alias_opens_that_project(proj, fzf, tmp_path):
    _alias(tmp_path / "Harbor", "aliases: HL")
    fzf.reply = "Harbor                  ·       ·    4   ················   20d\n"
    result, cd_file = _pick(proj, tmp_path)
    assert result.exit_code == 0 and cd_file.read_text() == str(tmp_path / "Harbor")


def test_preview_goes_beside_the_list_only_when_the_terminal_has_room_for_both(proj):
    lines = ["x" * 77]  # the list's text; the room around it is FZF_CHROME wide
    assert proj._preview_window(lines, 137) == "right,50,border-left"  # exactly PREVIEW_MIN left over
    assert proj._preview_window(lines, 136) == "down,50%,border-top"  # one short: below the list instead
    assert proj._preview_window(lines, 80) == "down,50%,border-top"
    assert proj._preview_window(lines, 300) == f"right,{proj.PREVIEW_MAX},border-left"  # a wide screen does not stretch it
    assert proj._preview_window(["\033[2m" + "x" * 77 + "\033[0m"], 137) == "right,50,border-left"  # colour codes take no room


def test_fzf_is_given_the_layout_that_fits_the_terminal(proj, fzf, tmp_path, monkeypatch):
    for columns, expected in ((200, f"right,{proj.PREVIEW_MAX},border-left"), (90, "down,50%,border-top")):
        monkeypatch.setattr(proj.shutil, "get_terminal_size", lambda columns=columns: os.terminal_size((columns, 50)))
        _pick(proj, tmp_path)
        assert f"--preview-window={expected}" in fzf.cmd


# the preview pane


def test_purpose_is_the_first_sentence_under_the_purpose_heading(proj, tmp_path):
    (tmp_path / "Harbor" / "CLAUDE.md").write_text("# Harbor\n\n## Purpose\n\nTrack the tide. More about it\nover two lines.\n\n## Layout\n")
    assert proj._purpose(tmp_path / "Harbor") == "Track the tide."
    (tmp_path / "Aurelian" / "CLAUDE.md").write_text("# Aurelian\n\n## Purpose\n\n## Layout\n")  # the scaffold's empty section
    assert proj._purpose(tmp_path / "Aurelian") == ""
    assert proj._purpose(tmp_path / "TOMLConfig") == ""
    (tmp_path / "TOMLConfig" / "CLAUDE.md").write_text("## Purpose\n\nA `skill` that delegates to **@helpers** (a bot). Second sentence.\n")
    assert proj._purpose(tmp_path / "TOMLConfig") == "A skill that delegates to @helpers (a bot)."  # plain text, no Markdown marks


def test_git_state_counts_changed_files_and_leaves_a_clean_repository_at_zero(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-01")
    assert proj._git_state(repo) == proj.Git("clean")  # the `##` header is not a change
    (repo / "new").write_text("x")
    (repo / "f0").write_text("changed")
    assert proj._git_state(repo) == proj.Git("dirty", 2)
    assert proj._git_state(tmp_path / "Aurelian") == proj.Git("no git")
    assert proj._git_status(repo) == "dirty"  # `proj ls` still gets its four words


def test_git_state_in_a_repository_with_no_commit_yet(proj, tmp_path):
    repo = tmp_path / "Harbor"
    repo.mkdir(exist_ok=True)
    _git(repo, "init", "-q")
    assert proj._git_state(repo) == proj.Git("clean")  # `## No commits yet on main`
    (repo / "new").write_text("x")
    assert proj._git_state(repo) == proj.Git("dirty", 1)


def test_git_state_counts_commits_not_pushed_to_the_upstream(proj, tmp_path):
    remote = tmp_path / "remote.git"
    _git(remote.mkdir() or remote, "init", "-q", "--bare")
    repo = _repo(tmp_path / "Harbor", "2026-11-01")
    assert proj._git_state(repo).ahead == 0  # no upstream: nothing to push to, not "every commit"
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "HEAD")
    assert proj._git_state(repo) == proj.Git("clean")
    for n in (1, 2):
        (repo / f"g{n}").write_text("x")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"local {n}")
    assert proj._git_state(repo) == proj.Git("clean", 0, 2)
    (repo / "f0").write_text("changed")
    assert proj._git_state(repo) == proj.Git("dirty", 1, 2)


def test_git_state_ahead_survives_a_branch_that_is_also_behind(proj, tmp_path):
    other = _repo(tmp_path / "other", "2026-11-01")
    _git(other, "branch", "-m", "main")
    repo = tmp_path / "Harbor"
    subprocess.run(["git", "clone", "-q", str(other), str(repo)], check=True, capture_output=True)
    (other / "up").write_text("x")  # the upstream moves on ...
    _git(other, "add", ".")
    _git(other, "commit", "-q", "-m", "upstream")
    _git(repo, "fetch", "-q")
    (repo / "mine").write_text("x")  # ... and so does the branch: `[ahead 1, behind 1]`
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "mine")
    assert proj._git_state(repo) == proj.Git("clean", 0, 1)


def test_git_state_ahead_of_a_branch_whose_upstream_is_gone(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-01")
    _git(repo, "branch", "base")
    _git(repo, "branch", "-u", "base")
    _git(repo, "branch", "-D", "base")  # `## main...base [gone]`
    assert proj._git_state(repo) == proj.Git("clean")


def test_git_line_says_branch_and_whether_there_is_uncommitted_work(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-01")
    _git(repo, "branch", "-m", "main")
    assert proj._git_line(repo, False) == "main  clean"
    (repo / "new").write_text("x")
    (repo / "f0").write_text("changed")
    assert proj._git_line(repo, False) == "main  2 changed"
    assert proj._git_line(tmp_path / "Aurelian", False) == "no git"


def test_git_state_and_the_preview_never_write_the_index_so_a_killed_git_leaves_no_lock(proj, tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)  # a shell that exports it must not make this pass
    repo = _repo(tmp_path / "Harbor", "2026-11-01")
    hour_ago = time.time() - 3600
    os.utime(repo / "f0", (hour_ago, hour_ago))  # same content, other stat data: a plain `git status` refreshes and writes the index
    index = repo / ".git" / "index"
    before = index.read_bytes(), index.stat().st_mtime_ns
    assert proj._git_state(repo) == proj.Git("clean")  # the list
    assert proj._git_line(repo, False).endswith("clean")  # the preview, the one fzf kills when the cursor moves on
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    _git(repo, "status", "--porcelain")  # the control: without GIT_OPTIONAL_LOCKS=0 the same status takes the lock and writes
    assert index.read_bytes() != before[0]


def test_every_git_proj_runs_has_optional_locks_off_in_its_own_environment(proj, tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    real_run, seen = subprocess.run, []

    def spy(cmd, **kwargs):
        if cmd[0] == "git":
            seen.append((cmd[3] if cmd[1] == "-C" else cmd[1], (kwargs.get("env") or {}).get("GIT_OPTIONAL_LOCKS")))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(proj.subprocess, "run", spy)
    repo = _repo(tmp_path / "Harbor", "2026-11-20")
    (repo / "TODO.md").write_text(LIST)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "list")
    seen.clear()  # the test's own setup above runs git too, without the variable
    proj._picker_menu("name", time.time(), False)
    proj._preview_text(repo, time.time())
    proj._scaffold("Fresh")
    assert {"status", "log", "rev-list", "init"} <= {command for command, _ in seen}
    assert {locks for _, locks in seen} == {"0"}
    assert "GIT_OPTIONAL_LOCKS" not in os.environ  # set for git alone: nvim and s.todo, which proj also starts, keep theirs


def test_recent_commits_are_newest_first_with_their_age(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-20", "2026-11-26")
    lines = proj._recent_commits(repo, NOW, 40)
    assert [line.split(None, 1)[1] for line in lines] == ["work 1", "work 0"]
    assert lines[0].split()[0] == "1d"


def test_preview_shows_purpose_git_head_heat_map_and_commits(proj, tmp_path):
    repo = _repo(tmp_path / "Harbor", "2026-11-20", "2026-11-26")
    (repo / "CLAUDE.md").write_text("# Harbor\n\n## Purpose\n\nTrack the tide.\n")
    (repo / "TODO.md").write_text(LIST)
    text = proj._preview_text(repo, NOW, columns=60)
    assert text.splitlines()[0] == "Track the tide."
    assert "Harbor: 1 in progress · 1 blocked · 3 open · 1 done" in text  # ([x] only, not [f]) s.todo's own head, live list only
    assert "ACTIVITY  last 26 weeks: 2 commits · 0 Claude sessions · 2 active days" in text
    assert text.count("■") > 26 * 7 and "RECENT COMMITS" in text and "work 1" in text


@pytest.mark.xfail(strict=True, reason="`tn todo` no longer reads project: (task 'restore it' was dropped, 2026-12-03); remove this mark if it does again")
def test_preview_head_leads_with_the_front_matter_name_not_the_folder(proj, tmp_path):
    (tmp_path / "Harbor").mkdir(exist_ok=True)
    (tmp_path / "Harbor" / "TODO.md").write_text("---\nproject: Vitals\n---\n\n" + LIST)
    text = proj._preview_text(tmp_path / "Harbor", NOW, columns=60)
    assert "Vitals: 1 in progress · 1 blocked · 3 open · 1 done" in text and "Harbor:" not in text


def test_preview_in_a_narrow_pane_draws_fewer_weeks(proj, tmp_path):
    text = proj._preview_text(tmp_path / "Harbor", NOW, columns=40)
    assert "last 17 weeks" in text
    assert max(len(line) for line in text.splitlines() if line.startswith("Mon ")) <= 40


def test_preview_survives_a_missing_and_an_unreadable_list(proj, tmp_path):
    assert "no TODO.md yet" in proj._preview_text(tmp_path / "Harbor", NOW)
    (tmp_path / "Aurelian" / "TODO.md").write_bytes(b"# Current\n\n- [ ] caf\xe9\n")
    assert "TODO.md unreadable" in proj._preview_text(tmp_path / "Aurelian", NOW)


def test_preview_command_takes_the_name_fzf_hands_over_and_is_hidden(proj, tmp_path, monkeypatch):
    from click.testing import CliRunner

    (tmp_path / "Harbor" / "TODO.md").write_text(LIST)
    monkeypatch.setenv("FZF_PREVIEW_COLUMNS", "50")
    monkeypatch.setenv("NO_COLOR", "1")  # plain text to compare; colour has its own test below
    result = CliRunner().invoke(proj.cli, ["preview", "Harbor  "])  # {1} keeps the separator
    assert result.exit_code == 0 and "Harbor: 1 in progress" in result.output and "last 22 weeks" in result.output
    assert "Scaffold a new folder" in CliRunner().invoke(proj.cli, ["preview", proj.NEW_PROJECT_SENTINEL]).output
    assert CliRunner().invoke(proj.cli, ["preview", "Nope"]).exit_code == 1
    assert "preview" not in CliRunner().invoke(proj.cli, ["--help"]).output


def test_preview_keeps_its_colour_when_piped_because_fzf_reads_it_as_a_pipe(proj, tmp_path, monkeypatch):
    from click.testing import CliRunner

    (tmp_path / "Harbor" / "TODO.md").write_text(LIST)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("PTODO_COLOR", raising=False)
    # CliRunner's output is not a tty, like the pipe fzf reads: click.echo would strip the codes without color=True
    assert "\033[" in CliRunner().invoke(proj.cli, ["preview", "Harbor"]).output
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\033[" not in CliRunner().invoke(proj.cli, ["preview", "Harbor"]).output
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("PTODO_COLOR", "off")
    assert "\033[" not in CliRunner().invoke(proj.cli, ["preview", "Harbor"]).output


def test_open_creates_the_todo_with_tn_todo_init_when_the_project_has_none(proj, calls, monkeypatch, tmp_path):
    _open(proj, monkeypatch, tmp_path, "Harbor")
    assert calls == [([sys.executable, "-m", "todonauta", "todo", "init"], {"cwd": tmp_path / "Harbor", "check": True})]


def test_tn_todo_init_really_makes_the_list(proj, tmp_path, monkeypatch):
    # The command `_ensure_todo` runs, run for real: the interpreter running the tests has the package.
    monkeypatch.setenv("TN_CD_FILE", str(tmp_path / "cd_file"))
    from click.testing import CliRunner

    result = CliRunner().invoke(proj.cli, ["open", "Harbor"])
    assert result.exit_code == 0, result.output
    assert "# Current" in (tmp_path / "Harbor" / "TODO.md").read_text()
    assert (tmp_path / "cd_file").read_text() == str(tmp_path / "Harbor")


def test_the_usage_line_says_tn(proj, capsys):
    assert proj.main(["ls", "--help"]) == 0
    assert capsys.readouterr().out.startswith("Usage: tn ls ")


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["open", "Nope"], 1), (["ls", "-s", "bogus"], 2), (["new", "Harbor"], 1), (["ls"], 0)],
    ids=["no such project", "bad sort key", "folder exists", "ls"],
)
def test_main_returns_the_exit_status(proj, argv, code, capsys):
    assert proj.main(argv) == code


def test_the_pane_types_tn_open(proj, tmp_path, monkeypatch):
    sent = []

    class Session:
        async def async_send_text(self, text):
            sent.append(text)

        async def async_activate(self):
            pass

        async def async_split_pane(self, vertical):
            return Session()

    class App:
        current_terminal_window = type("W", (), {"current_tab": type("T", (), {"current_session": Session()})})

    class FakeIterm2:
        @staticmethod
        async def async_get_app(connection):
            return App()

        @staticmethod
        def run_until_complete(coro):
            import asyncio

            asyncio.get_event_loop().run_until_complete(coro(object()))

    monkeypatch.setitem(sys.modules, "iterm2", FakeIterm2)
    monkeypatch.setattr(proj.asyncio, "sleep", lambda _s: _nothing())
    proj._open_pane(tmp_path / "Harbor", split=True)
    assert sent == ["tn open Harbor\n"]


async def _nothing():
    return None


def test_split_without_iterm2_says_how_to_install_it(proj, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "iterm2", None)  # `import iterm2` raises ImportError
    from click.testing import CliRunner

    result = CliRunner().invoke(proj.cli, ["open", "-w", "split", "Harbor"])
    assert result.exit_code == 1
    assert "need the iterm2 package" in result.output and "todonauta[iterm2]" in result.output


@pytest.mark.parametrize(
    "argv, where",
    [
        (["open", "Harbor"], "same"),
        (["open", "-w", "window", "Harbor"], "window"),
        (["-w", "split", "open", "Harbor"], "split"),  # the group's -w, which `open` used to ignore
        (["-ws", "open", "Harbor"], "split"),
        (["--where", "window", "open", "Harbor"], "window"),
        (["-w", "split", "open", "-w", "same", "Harbor"], "same"),  # the command's own -w wins
        (["-w", "split", "open", "-w", "w", "Harbor"], "window"),
    ],
)
def test_open_takes_where_from_its_own_option_then_the_groups(proj, argv, where, monkeypatch):
    from click.testing import CliRunner

    opened = []
    monkeypatch.setattr(proj, "_open_project", lambda path, where: opened.append((path.name, where)))
    result = CliRunner().invoke(proj.cli, argv)
    assert result.exit_code == 0, result.output
    assert opened == [("Harbor", where)]


def test_ctrl_c_during_the_scan_prints_only_aborted(proj, tmp_path):
    # The child imports `todonauta.picker` by that name (the pool pickles its job function by module name). Ctrl-C in a terminal is a SIGINT to the whole process group, the
    # scan's workers too; without the pool's initializer each printed its own "Process ForkPoolWorker-N:" above "Aborted!".
    # The child runs in a group of its own, so the signal spares pytest; each worker says when it is in a walk and then waits,
    # so the signal lands mid-scan, every worker started.
    paths = {name: str(getattr(proj, name)) for name in ("PROJECTS_DIR", "CLAUDE_PROJECTS", "PICKER_PREFS", "BASELINE_CACHE")}
    child = f"""
import os, time
from pathlib import Path
from todonauta import picker
for name, path in {paths!r}.items():
    setattr(picker, name, Path(path))
picker.SCAN_PROCESSES = 2
real, parent = os.scandir, os.getpid()
def scandir(top):
    if os.getpid() == parent:
        return real(top)
    print("walking", flush=True)
    time.sleep(60)
os.scandir = scandir
picker.cli.main(["ls"], prog_name="tn")
"""
    p = subprocess.Popen(
        [sys.executable, "-c", child], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    guard = threading.Timer(30, os.killpg, (p.pid, signal.SIGKILL))  # a hung child fails the test instead of hanging it
    guard.start()
    try:
        walking = [p.stdout.readline() for _ in range(2)]
        if walking == ["walking\n"] * 2:
            os.killpg(p.pid, signal.SIGINT)
        _, err = p.communicate()
    finally:
        guard.cancel()
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
    assert walking == ["walking\n"] * 2, err
    assert (p.returncode, err.strip()) == (1, "Aborted!")


# ---- `tn new`'s .envrc tab colour (ADR-060), behind `new_tab_color` in config.toml ----------------------------------------------
# The three tests above that write the .envrc run with the switch on (the fixture sets it, as the author's config.toml does).
# These check the switch itself, and the colour code.


def _tn_new(proj, tmp_path, name):
    from click.testing import CliRunner

    result = CliRunner().invoke(proj.cli, ["new", name])
    assert result.exit_code == 0, result.output
    assert result.output == f"{tmp_path / name}\n"  # the bare path, which callers read
    return tmp_path / name


def test_tn_new_writes_no_envrc_while_new_tab_color_is_off(proj, tmp_path, monkeypatch):
    monkeypatch.setattr(proj, "NEW_TAB_COLOR", False)  # what no config.toml gives
    made = _tn_new(proj, tmp_path, "Fresh")
    assert sorted(p.name for p in made.iterdir()) == [".git", "CLAUDE.md"]


def test_tn_new_with_new_tab_color_on_writes_a_colour_far_from_every_one_in_use(proj, tmp_path):
    (tmp_path / "Aurelian" / ".envrc").write_text('export iterm_background=green\nexport iterm_tab_color="0 140 70"\n')
    (tmp_path / "Harbor" / "Dock").mkdir()
    (tmp_path / "Harbor" / "Dock" / ".envrc").write_text("iterm_tab_color='60 50 160'\n")  # a sub-folder's counts too
    (tmp_path / "TOMLConfig" / ".envrc").write_text("export iterm_tab_color=Purple  # a name\n")
    made = _tn_new(proj, tmp_path, "Fresh")
    match = re.fullmatch(r'export iterm_tab_color="(\d{1,3}) (\d{1,3}) (\d{1,3})"\n', (made / ".envrc").read_text())
    assert match, (made / ".envrc").read_text()
    color = tuple(int(n) for n in match.groups())
    assert all(0 <= n <= 255 for n in color) and max(color) >= 140 and max(color) - min(color) >= 60  # clear: not dark, not grey
    for other in (*proj.SHELL_TAB_COLORS, (0, 140, 70), (60, 50, 160), proj.TAB_COLOR_NAMES["purple"]):
        assert proj._color_distance(color, other) > 100, other


def test_the_package_reads_tab_colours_of_names_numbers_and_sub_folders_and_skips_the_rest(proj, tmp_path):
    (tmp_path / ".envrc").write_text('export iterm_tab_color="1 2 3"\n')  # the projects folder's own: not a project
    (tmp_path / "Aurelian" / ".envrc").write_text('export iterm_tab_color="banana"\nexport iterm_tab_color="0 0 256"\n')
    (tmp_path / "Harbor" / "Dock").mkdir()
    (tmp_path / "Harbor" / "Dock" / ".envrc").write_text("iterm_tab_color='60 50 160'\n")
    (tmp_path / "TOMLConfig" / ".envrc").write_bytes(b'export iterm_tab_color="9 9 9"\n\xff\n')  # not UTF-8
    (tmp_path / "Harbor" / "Dock" / "Deep").mkdir()
    (tmp_path / "Harbor" / "Dock" / "Deep" / ".envrc").write_text('export iterm_tab_color="4 5 6"\n')  # three levels down
    assert sorted(proj._tab_colors_in_use()) == [(0, 0, 255), (60, 50, 160)]


def test_the_new_project_preview_names_the_envrc_only_while_the_switch_is_on(proj, monkeypatch):
    from click.testing import CliRunner

    def preview():
        return CliRunner().invoke(proj.cli, ["preview", proj.NEW_PROJECT_SENTINEL]).output

    assert "an .envrc with a tab colour" in preview()
    monkeypatch.setattr(proj, "NEW_TAB_COLOR", False)
    assert "Scaffold a new folder" in preview() and ".envrc" not in preview()
