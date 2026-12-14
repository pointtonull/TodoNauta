"""Tests for `todonauta.delegate` (the author's t.delegate, carried). Project folders live in tmp_path and the real `tn todo`
does the adding there: no real project (or the personal list) is touched."""

import importlib.util
import io
import os
import stat
import subprocess
import sys

import pytest

# The module the tests load afresh each time, and the two commands the few that run them as processes use.
DELEGATE_FILE = importlib.util.find_spec("todonauta.delegate").origin
T_DELEGATE = [sys.executable, "-m", "todonauta.delegate"]
TN_TODO = [sys.executable, "-m", "todonauta", "todo"]
EMPTY = "# Current\n\n# Backlog\n"

PERSONAL = """\
# Current

- [ ] Library: Piano: Left hand scales
- [ ] Aurelian: fix sync downtimes
- [ ] migrate: organize copied files
- [f] Library: dropped one
- [x] Aurelian: done one

# Backlog

- [ ] Music: unify playlists
- [ ] garage: assemble shelf
- [-] Library: in progress one

# Tue 24 Nov 2026 22:49:31 GMT

- [ ] Aurelian: lives in a snapshot
"""


def _load():
    spec = importlib.util.spec_from_file_location("todonauta.delegate", DELEGATE_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    """delegate runs the real `tn todo add`, whose similar-task check asks a local model and then Haiku (`claude -p`, the
    tasks leave the machine) when the project's list has open tasks. A test never asks a model (test_s_todo's fixture does the same).
    The developer's own $XDG_CONFIG_HOME would point `tn` at their config.toml (ADR-063): the tests that move HOME mean to be alone."""
    monkeypatch.setenv("PTODO_SIMILAR", "off")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.fixture()
def td(tmp_path, monkeypatch):
    module = _load()
    projects = tmp_path / "Projects"
    for name in ("Aurelian", "Library", "Music"):
        (projects / name).mkdir(parents=True)
        (projects / name / "TODO.md").write_text(EMPTY)
    (projects / "Hotel").mkdir()  # a folder with no TODO.md yet: still a project, its list is made when a task goes there
    monkeypatch.setattr(module, "PROJECT_ROOTS", [projects, tmp_path / "private"])
    setattr(module, "projects", projects)  # where the fixture made the projects
    return module


def raw_todo(td, name):
    """The project's TODO.md exactly as it is on disk."""
    return (td.projects / name / "TODO.md").read_text()


def todo_of(td, name):
    """The project's list once the tasks waiting in its todo.d/ are merged: what the next s.todo change makes of it."""
    subprocess.run([*TN_TODO, "import"], cwd=td.projects / name, check=True, capture_output=True)
    return raw_todo(td, name)


def waiting(td, name):
    """{file name: content} of the project's todo.d/ (the .gitignore inside is not a task)."""
    return {f.name: f.read_text() for f in sorted((td.projects / name / "todo.d").glob("*.md"))}


def run(td, text):
    """-> (new list text, moved, failed, left)"""
    out, moved, failed, left = td.delegate(text.splitlines(), td.find_projects(td.PROJECT_ROOTS))
    return "\n".join(out) + "\n", moved, failed, left


def test_moves_to_the_projects_section_without_the_label(td):
    out, moved, failed, _ = run(td, PERSONAL)
    assert moved == {"Library": 1, "Aurelian": 1, "Music": 1}
    assert not failed
    assert "Library: Piano" not in out and "fix sync" not in out and "unify playlists" not in out
    assert todo_of(td, "Library") == "# Current\n\n- [ ] Piano: Left hand scales\n\n# Backlog\n"
    assert todo_of(td, "Aurelian") == "# Current\n\n- [ ] fix sync downtimes\n\n# Backlog\n"
    assert todo_of(td, "Music") == "# Current\n\n# Backlog\n\n- [ ] unify playlists\n"


def test_a_long_task_moves_as_written_s_todo_add_limits_only_what_claude_adds(td):
    """`s.todo add` refuses lines over 200 characters; a task the user wrote must still move, word for word."""
    text = "Aurelian: " + "word " * 80 + "end"
    out, moved, failed, _ = run(td, f"# Current\n\n- [ ] {text}\n")
    assert moved == {"Aurelian": 1} and not failed
    assert "word word" not in out
    assert todo_of(td, "Aurelian") == f"# Current\n\n- [ ] {text.removeprefix('Aurelian: ')}\n\n# Backlog\n"


def test_a_projects_list_is_never_edited_only_its_inbox_is_written(td):
    """The point of todo.d/: nvim or another session may have TODO.md open; a new file cannot clobber their edit."""
    run(td, PERSONAL)
    for name in ("Aurelian", "Library", "Music"):
        assert raw_todo(td, name) == EMPTY  # byte for byte
    assert list(waiting(td, "Aurelian").values()) == ["# Current\n\n- [ ] fix sync downtimes\n"]
    assert list(waiting(td, "Library").values()) == ["# Current\n\n- [ ] Piano: Left hand scales\n"]
    assert list(waiting(td, "Music").values()) == ["# Backlog\n\n- [ ] unify playlists\n"]
    assert not list((td.projects / "Aurelian" / "todo.d").glob("*.tmp"))
    assert not (td.projects / "Hotel" / "todo.d").exists()


def test_the_next_s_todo_change_merges_what_was_delegated(td):
    run(td, "# Current\n\n- [ ] Aurelian: urgent\n\n# Backlog\n\n- [ ] Aurelian: later\n")
    res = subprocess.run([*TN_TODO, "head"], cwd=td.projects / "Aurelian", capture_output=True, text=True, check=True)
    assert "+ 2 waiting in todo.d/" in res.stdout and "urgent" not in res.stdout  # visible, not yet in the list
    res = subprocess.run([*TN_TODO, "add", "mine"], cwd=td.projects / "Aurelian", capture_output=True, text=True, check=True)
    assert "imported 2 task(s) from todo.d/" in res.stdout
    assert raw_todo(td, "Aurelian") == "# Current\n\n- [ ] urgent\n\n# Backlog\n\n- [ ] later\n- [ ] mine\n"
    assert waiting(td, "Aurelian") == {}


def test_everything_else_stays(td):
    out, *_ = run(td, PERSONAL)
    assert "- [ ] migrate: organize copied files" in out  # no such project
    assert "- [ ] garage: assemble shelf" in out
    assert "- [f] Library: dropped one" in out  # dropped and done are history
    assert "- [x] Aurelian: done one" in out
    assert "- [-] Library: in progress one" in out  # in progress stays where it is
    assert out.endswith("# Tue 24 Nov 2026 22:49:31 GMT\n\n- [ ] Aurelian: lives in a snapshot\n")


def test_label_matches_case_insensitively_and_keeps_the_text_case(td):
    out, moved, *_ = run(td, "# Backlog\n\n- [ ] aurelian: Fix Sync\n")
    assert moved == {"Aurelian": 1}
    assert "- [ ] Fix Sync" in todo_of(td, "Aurelian")
    assert "Fix" not in out


def test_only_the_first_label_counts(td):
    _, moved, *_ = run(td, "# Backlog\n\n- [ ] Library: Aurelian: both names\n- [ ] setup: Aurelian: neither first\n")
    assert moved == {"Library": 1}
    assert "- [ ] Aurelian: both names" in todo_of(td, "Library")


def run_created(td, text):
    """-> (new list text, moved, failed, created): `run`, plus the projects whose TODO.md the call made."""
    created = []
    out, moved, failed, _ = td.delegate(text.splitlines(), td.find_projects(td.PROJECT_ROOTS), created)
    return "\n".join(out) + "\n", moved, failed, created


def test_a_folder_without_todo_md_gets_one_and_the_task(td):
    """ADR-009: it used to be skipped, so `Hotel: hunt` stayed in the personal list and nothing said why."""
    out, moved, failed, created = run_created(td, "# Backlog\n\n- [ ] Hotel: hunt\n")
    assert moved == {"Hotel": 1} and not failed and created == ["Hotel"]
    assert "Hotel" not in out
    assert raw_todo(td, "Hotel") == EMPTY  # an empty list, as `s.todo init` writes it; the task waits in todo.d/
    assert list(waiting(td, "Hotel").values()) == ["# Backlog\n\n- [ ] hunt\n"]
    assert todo_of(td, "Hotel") == "# Current\n\n# Backlog\n\n- [ ] hunt\n"


def test_the_list_is_made_once_for_several_tasks_and_never_again(td):
    text = "# Current\n\n- [ ] Hotel: viewing\n\n# Backlog\n\n- [ ] Hotel: hunt\n"
    _, moved, _, created = run_created(td, text)
    assert moved == {"Hotel": 2} and created == ["Hotel"]
    (td.projects / "Hotel" / "TODO.md").write_text("# Current\n\n- [ ] mine\n\n# Backlog\n")
    _, moved, _, created = run_created(td, text)  # the list exists now: left alone, nothing reported as created
    assert moved == {"Hotel": 2} and created == []
    assert raw_todo(td, "Hotel") == "# Current\n\n- [ ] mine\n\n# Backlog\n"
    assert len(waiting(td, "Hotel")) == 2  # queueing the same task again replaced its file


def test_the_list_is_made_in_the_folder_even_when_it_sits_inside_another_repository(td):
    """`s.todo init` alone writes at the git root: for a folder with no repo of its own that would be the wrong file."""
    subprocess.run(["git", "init", "-q", str(td.projects)], check=True)
    run_created(td, "# Backlog\n\n- [ ] Hotel: hunt\n")
    assert (td.projects / "Hotel" / "TODO.md").is_file()
    assert not (td.projects / "TODO.md").exists()


def test_a_list_that_cannot_be_made_keeps_the_task_and_says_why(td):
    folder = td.projects / "Hotel"
    folder.chmod(0o500)  # read-only: s.todo init cannot write the file
    try:
        out, moved, failed, created = run_created(td, "# Backlog\n\n- [ ] Hotel: hunt\n- [ ] Music: pay\n")
    finally:
        folder.chmod(0o700)
    assert moved == {"Music": 1} and created == []
    assert "- [ ] Hotel: hunt" in out and "Music: pay" not in out
    assert len(failed) == 1 and failed[0][0] == "- [ ] Hotel: hunt" and failed[0][1]
    assert not (folder / "TODO.md").exists() and not (folder / "todo.d").exists()


def test_a_folder_that_is_not_visible_is_not_a_project(td):
    (td.projects / ".git").mkdir()
    (td.projects / "notes.txt").write_text("a file")
    (td.projects / "CLAUDE.md").write_text("a file, not a folder")
    names = set(td.find_projects(td.PROJECT_ROOTS))
    assert {"hotel", "library", "aurelian", "music"} <= names
    assert not names & {".git", "notes.txt", "claude.md"}
    out, moved, *_ = run(td, "# Backlog\n\n- [ ] notes.txt: x\n- [ ] CLAUDE.md: y\n")
    assert moved == {} and "notes.txt: x" in out


def test_a_label_without_a_body_stays(td):
    _, moved, *_ = run(td, "# Backlog\n\n- [ ] Aurelian:\n- [ ] Aurelian: \n- [ ] Aurelian\n")
    assert moved == {}


@pytest.mark.parametrize("line", ["- [ ] Library: backups+", "- [ ] Library: weekly+: review"])
def test_recurring_tasks_stay(td, line):
    out, moved, _, left = run(td, f"# Backlog\n\n{line}\n")
    assert moved == {}
    assert line in out
    assert [reason for reason, _ in left] == ["recurring"]


@pytest.mark.parametrize("text", ["explore backups +", "weekly+: review +"])
def test_an_exploratory_task_moves_like_any_other_and_keeps_its_plus(td, text):
    """A lone `+` after a space ends an exploratory task (ADR-017), not a recurring one; `is_recurring` leaves that shape to it."""
    out, moved, _, left = run(td, f"# Backlog\n\n- [ ] Library: {text}\n")
    assert moved == {"Library": 1} and not left
    assert "Library" not in out
    assert list(waiting(td, "Library").values()) == [f"# Backlog\n\n- [ ] {text}\n"]


def test_the_dry_run_says_an_exploratory_task_would_move(td):
    shown = td.preview(["# Backlog", "", "- [ ] Library: explore backups +"], td.find_projects(td.PROJECT_ROOTS))
    assert shown == "would move 1 tasks to 1 projects:\nLibrary (1)\n  [Backlog] explore backups +"


@pytest.mark.parametrize(
    ("text", "recurring"),
    [
        ("Library: backups+", True),
        ("Library: weekly+: review", True),
        ("Library: explore it +", False),
        ("Library: a +  ", False),  # the `+` ends the text up to trailing blanks, as ADR-017's mark does
        ("Library: a + b", False),
        ("Library: +", False),
    ],
)
def test_is_recurring_keeps_a_glued_plus_and_plus_colon_and_leaves_a_lone_plus_to_adr_017(td, text, recurring):
    assert td.is_recurring(text) is recurring


def test_a_priority_label_moves_the_whole_line(td):
    out, moved, *_ = run(td, "# Backlog\n\n- [ ] Aurelian!!: urgent thing\n")
    assert moved == {"Aurelian": 1}
    assert "- [ ] Aurelian!!: urgent thing" in todo_of(td, "Aurelian")  # the sorter counts the !
    assert "urgent" not in out


def test_a_body_that_starts_with_a_dash_is_not_an_option(td):
    _, moved, failed, _ = run(td, "# Backlog\n\n- [ ] Aurelian: --dry-run flag for x\n")
    assert moved == {"Aurelian": 1} and not failed
    assert "- [ ] --dry-run flag for x" in todo_of(td, "Aurelian")


def test_running_twice_adds_no_second_copy(td):
    """Undo in nvim brings the task back into the buffer; the next run only removes it again."""
    text = "# Current\n\n- [ ] Aurelian: once\n\n# Backlog\n\n- [ ] Aurelian: and once\n"
    run(td, text)
    first = todo_of(td, "Aurelian")
    out, moved, failed, _ = run(td, text)
    assert todo_of(td, "Aurelian") == first
    assert first.count("- [ ] once") == 1 and first.count("- [ ] and once") == 1
    assert moved == {"Aurelian": 2} and not failed
    assert "Aurelian" not in out


def test_running_twice_before_the_merge_queues_each_task_once(td):
    """Undo in nvim, `,mtt` again, and s.todo has not merged yet: the same task names the same file."""
    text = "# Current\n\n- [ ] Aurelian: once\n\n# Backlog\n\n- [ ] Aurelian: and once\n"
    run(td, text)
    first = waiting(td, "Aurelian")
    _, moved, failed, _ = run(td, text)
    assert waiting(td, "Aurelian") == first and len(first) == 2
    assert moved == {"Aurelian": 2} and not failed
    assert todo_of(td, "Aurelian") == "# Current\n\n- [ ] once\n\n# Backlog\n\n- [ ] and once\n"


def test_the_same_text_in_two_sections_is_one_task(td):
    _, moved, *_ = run(td, "# Current\n\n- [ ] Aurelian: same\n\n# Backlog\n\n- [ ] Aurelian: same\n")
    assert moved == {"Aurelian": 2}
    assert todo_of(td, "Aurelian").count("same") == 1


def test_a_done_task_in_the_project_does_not_block_a_new_one(td):
    (td.projects / "Aurelian" / "TODO.md").write_text("# Current\n\n- [x] again\n\n# Backlog\n")
    run(td, "# Backlog\n\n- [ ] Aurelian: again\n")
    assert todo_of(td, "Aurelian").count("again") == 2


def test_a_blocked_task_in_the_project_is_only_removed_here(td):
    """A [b] copy is work still to do (like `similar_candidates` in s.todo): the task leaves this list and queues no second copy."""
    (td.projects / "Aurelian" / "TODO.md").write_text("# Current\n\n- [b] stuck on a reply\n\n# Backlog\n\n- [-] under way\n")
    out, moved, failed, _ = run(td, "# Current\n\n- [ ] Aurelian: stuck on a reply\n- [ ] Aurelian: under way\n")
    assert moved == {"Aurelian": 2} and not failed
    assert "Aurelian" not in out
    assert waiting(td, "Aurelian") == {}
    assert todo_of(td, "Aurelian") == "# Current\n\n- [b] stuck on a reply\n\n# Backlog\n\n- [-] under way\n"


def test_a_moved_or_wont_do_task_in_the_project_does_not_block_a_new_one(td):
    """[m] and [w] are finished like [x] and [f]: only [ ], [-] and [b] count as open there."""
    (td.projects / "Aurelian" / "TODO.md").write_text("# Current\n\n- [m] handed on\n- [w] not wanted\n\n# Backlog\n")
    run(td, "# Current\n\n- [ ] Aurelian: handed on\n- [ ] Aurelian: not wanted\n")
    text = todo_of(td, "Aurelian")
    assert text.count("- [ ] handed on") == 1 and text.count("- [ ] not wanted") == 1


def test_the_added_order_follows_the_list(td):
    run(td, "# Backlog\n\n- [ ] Aurelian: one\n- [ ] Aurelian: two\n- [ ] Aurelian: three\n")
    assert todo_of(td, "Aurelian") == "# Current\n\n# Backlog\n\n- [ ] one\n- [ ] two\n- [ ] three\n"


def test_a_failed_add_keeps_the_task_and_says_why(td, tmp_path, monkeypatch):
    fake = tmp_path / "s.todo"
    fake.write_text("#!/bin/sh\necho 'boom: disk full' >&2\nexit 2\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(td, "S_TODO", fake)
    out, moved, failed, _ = run(td, "# Backlog\n\n- [ ] Aurelian: stuck\n")
    assert moved == {}
    assert "- [ ] Aurelian: stuck" in out
    assert failed == [("- [ ] Aurelian: stuck", "boom: disk full")]
    assert "failed" in td.summary(moved, failed) and "boom: disk full" in td.summary(moved, failed)


def test_a_section_left_empty_keeps_one_blank_line(td):
    out, *_ = run(td, "# Current\n\n- [ ] Aurelian: a\n- [ ] Aurelian: b\n\n# Backlog\n\n- [ ] other: c\n")
    assert out == "# Current\n\n# Backlog\n\n- [ ] other: c\n"


def test_nothing_to_move_returns_the_input_untouched(td):
    text = "# Current\n\n\n- [ ] other: a\n\n\n# Backlog\n"
    out, moved, failed, left = run(td, text)
    assert out == text and moved == {} and not failed and not left


def test_text_before_a_heading_is_not_delegated(td):
    _, moved, *_ = run(td, "- [ ] Aurelian: no section yet\n# Backlog\n")
    assert moved == {}


def test_documents_projects_wins_over_the_private_root(td, tmp_path):
    (tmp_path / "private" / "Aurelian").mkdir(parents=True)
    (tmp_path / "private" / "Aurelian" / "TODO.md").write_text(EMPTY)
    run(td, "# Backlog\n\n- [ ] Aurelian: here\n")
    assert "here" in todo_of(td, "Aurelian")
    assert (tmp_path / "private" / "Aurelian" / "TODO.md").read_text() == EMPTY
    assert not (tmp_path / "private" / "Aurelian" / "todo.d").exists()


def test_the_private_root_is_searched_too(td, tmp_path):
    (tmp_path / "private" / "side-quest").mkdir(parents=True)
    (tmp_path / "private" / "side-quest" / "TODO.md").write_text(EMPTY)
    _, moved, *_ = run(td, "# Backlog\n\n- [ ] side-quest: call\n")
    assert moved == {"side-quest": 1}


def test_summary_names_the_counts(td):
    assert td.summary({"Library": 38, "Music": 1}, []) == "delegated 39: Library 38, Music 1"
    assert td.summary({}, []) == ""


def test_summary_says_which_lists_it_made_on_the_one_line_nvim_notifies(td):
    assert td.summary({"Hotel": 1}, [], ["Hotel"]) == "delegated 1: Hotel 1 (created TODO.md in Hotel)"
    assert td.summary({"Music": 2, "Hotel": 1}, [], ["Hotel", "Shed"]) == "delegated 3: Music 2, Hotel 1 (created TODO.md in Hotel, Shed)"
    assert td.summary({}, [], ["Hotel"]) == "created TODO.md in Hotel"  # made, but no task went in: shown next to the failure


def test_dry_run_lists_without_writing(td):
    text = PERSONAL.replace("- [-] Library: in progress one\n", "- [-] Library: in progress one\n- [ ] Library: weekly+\n")
    shown = td.preview(text.splitlines(), td.find_projects(td.PROJECT_ROOTS))
    assert shown.startswith("would move 3 tasks to 3 projects:\nLibrary (1)\n  [Current] Piano: Left")
    assert "  [Backlog] unify playlists" in shown
    assert shown.endswith("would leave 1 in place:\n  (recurring) Library: weekly+")
    for name in ("Aurelian", "Library", "Music"):
        assert raw_todo(td, name) == EMPTY
        assert not (td.projects / name / "todo.d").exists()  # not even the inbox
    assert td.preview(["# Backlog", "", "- [ ] other: x"], td.find_projects(td.PROJECT_ROOTS)) == "nothing to delegate"


def test_dry_run_names_the_list_it_would_make_and_makes_nothing(td):
    shown = td.preview(["# Backlog", "", "- [ ] Hotel: hunt", "- [ ] Music: pay"], td.find_projects(td.PROJECT_ROOTS))
    assert "Hotel (1, no TODO.md yet: it would be created)\n  [Backlog] hunt" in shown
    assert "Music (1)\n" in shown  # a project with a list is not marked
    assert not (td.projects / "Hotel" / "TODO.md").exists() and not (td.projects / "Hotel" / "todo.d").exists()


def test_cli_filter_and_exit_codes(td, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(PERSONAL))
    assert td.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("# Current\n\n- [ ] migrate: organize copied files\n")
    assert captured.out.endswith("lives in a snapshot\n")
    assert captured.err == "delegated 3: Library 1, Aurelian 1, Music 1\n"

    assert td.main(["--dry-run", "/no/such/file"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("t.delegate: FileNotFoundError")


def test_cli_reports_a_made_list_in_one_line_on_stderr(td, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("# Current\n\n- [ ] Hotel: hunt\n- [ ] other: x\n"))
    assert td.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out == "# Current\n\n- [ ] other: x\n"
    assert captured.err == "delegated 1: Hotel 1 (created TODO.md in Hotel)\n"
    assert (td.projects / "Hotel" / "TODO.md").read_text() == EMPTY


def test_cli_without_a_trailing_newline_keeps_it_that_way(td, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("# Backlog\n\n- [ ] other: x"))
    assert td.main([]) == 0
    assert capsys.readouterr().out == "# Backlog\n\n- [ ] other: x"


def test_the_real_script_runs_as_a_command(tmp_path):
    """stdin/stdout/stderr and the real `tn todo`, as nvim runs them (as processes), in a fake $HOME."""
    home = tmp_path / "home"
    project = home / "Documents" / "Projects" / "Aurelian"
    project.mkdir(parents=True)
    (project / "TODO.md").write_text(EMPTY)
    env = {**os.environ, "HOME": str(home)}

    res = subprocess.run([*T_DELEGATE, "--help"], capture_output=True, text=True, env=env)
    assert res.returncode == 0 and "Move tasks from the personal todo list" in res.stdout

    res = subprocess.run([*T_DELEGATE, "--dry-run", str(tmp_path / "nope")], capture_output=True, text=True, env=env)
    assert res.returncode == 1 and res.stdout == ""

    res = subprocess.run(T_DELEGATE, input=PERSONAL, capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert "Aurelian: fix sync" not in res.stdout and "Library: Piano" in res.stdout  # Library has no TODO.md here
    assert res.stderr == "delegated 1: Aurelian 1\n"
    assert (project / "TODO.md").read_text() == EMPTY  # only the inbox was written
    res = subprocess.run([*TN_TODO, "import"], cwd=project, capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert "- [ ] fix sync downtimes" in (project / "TODO.md").read_text()


def test_the_real_script_makes_a_missing_list_in_a_fake_home(tmp_path):
    """The create path end to end, as nvim runs it: a project folder with no TODO.md, then the owner's own `import`."""
    home = tmp_path / "home"
    events = home / "Documents" / "Projects" / "Events"
    events.mkdir(parents=True)
    env = {**os.environ, "HOME": str(home)}

    res = subprocess.run([*T_DELEGATE, "--dry-run"], input="# Current\n\n- [ ] Events: book the room\n", capture_output=True, text=True, env=env)
    assert res.returncode == 0 and "Events (1, no TODO.md yet: it would be created)" in res.stdout
    assert not (events / "TODO.md").exists() and not (events / "todo.d").exists()  # the dry run wrote nothing

    res = subprocess.run(T_DELEGATE, input="# Current\n\n- [ ] Events: book the room\n- [ ] keep\n", capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "# Current\n\n- [ ] keep\n"
    assert res.stderr == "delegated 1: Events 1 (created TODO.md in Events)\n"
    assert (events / "TODO.md").read_text() == EMPTY
    res = subprocess.run([*TN_TODO, "import"], cwd=events, capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert (events / "TODO.md").read_text() == "# Current\n\n- [ ] book the room\n\n# Backlog\n"


# ---- aliases: the `aliases:` key of a project's TODO.md front matter names it too (TodoNauta ADR-012)


def front(td, name, *lines, body=EMPTY):
    """Give the project's TODO.md a `---` front matter block holding `lines`."""
    (td.projects / name / "TODO.md").write_text("---\n" + "".join(f"{line}\n" for line in lines) + "---\n\n" + body)


def routes(td):
    return td.scan_projects(td.PROJECT_ROOTS)[0]


def test_an_alias_in_the_front_matter_routes_like_the_folder_name(td):
    front(td, "Music", "project: Music", "aliases: MN")
    out, moved, failed, _ = run(td, "# Current\n\n- [ ] MN: pay the tax\n- [ ] mn: lowercase too\n- [ ] keep\n")
    assert moved == {"Music": 2} and not failed
    assert out == "# Current\n\n- [ ] keep\n"
    assert "- [ ] pay the tax" in todo_of(td, "Music") and "- [ ] lowercase too" in todo_of(td, "Music")  # label stripped, as for a folder name


def test_aliases_are_comma_separated_and_may_be_quoted(td):
    front(td, "Music", 'aliases: "MN, Cash"')
    front(td, "Library", "aliases: ln,  study ")
    assert {a: f.name for a, f in routes(td).items() if a in {"mn", "cash", "ln", "study"}} == {
        "mn": "Music", "cash": "Music", "ln": "Library", "study": "Library"}


def test_aliases_of_keeps_the_case_as_written_only_when_asked(td):
    front(td, "Music", 'aliases: "MN, Cash"', "project: Music")
    assert td.aliases_of(td.projects / "Music") == ["mn", "cash"]  # what the routes match on
    assert td.aliases_of(td.projects / "Music", fold=False) == ["MN", "Cash"]  # what `proj`'s picker shows


def test_the_folder_name_beats_an_alias_and_find_projects_still_lists_the_folders(td):
    front(td, "Library", "aliases: music, ln")
    assert routes(td)["music"] == td.projects / "Music"
    assert routes(td)["ln"] == td.projects / "Library"
    assert td.scan_projects(td.PROJECT_ROOTS)[1] == {}  # a folder name winning is no clash: nobody is left without a project
    assert {"aurelian", "library", "music", "hotel"} <= set(td.find_projects(td.PROJECT_ROOTS))


def test_an_alias_two_projects_claim_routes_nowhere_and_the_dry_run_says_so(td):
    front(td, "Aurelian", "aliases: tn")
    front(td, "Library", "aliases: TN")
    found, clashes = td.scan_projects(td.PROJECT_ROOTS)
    assert "tn" not in found and clashes == {"tn": ["Aurelian", "Library"]}
    text = "# Current\n\n- [ ] TN: ambiguous\n- [ ] Music: fine\n"
    out, moved, _, left = run(td, text)
    assert moved == {"Music": 1} and "- [ ] TN: ambiguous" in out and left == []  # the real run only keeps it
    shown = td.preview(text.splitlines(), found, clashes)
    assert "would leave 1 in place:" in shown and "(alias 'tn' is claimed by Aurelian and Library) TN: ambiguous" in shown


def test_two_names_for_one_folder_are_one_project_not_a_clash(td):
    (td.projects / "Alias").symlink_to(td.projects / "Music")
    front(td, "Music", "aliases: mn")
    found, clashes = td.scan_projects(td.PROJECT_ROOTS)
    assert clashes == {} and found["mn"].resolve() == (td.projects / "Music").resolve()


@pytest.mark.parametrize(
    "content",
    [
        b"aliases: mn\n\n# Current\n",  # no front matter: a stray line is ordinary text
        b"---\naliases: mn\n\n# Current\n",  # a block that is never closed is ordinary text (ADR-003)
        b"---\nproject: Music\n---\n\n# Current\n\n- [ ] aliases: mn\n",  # the key only counts inside the block
        b"---\naliases: a:b, , \n---\n",  # a ':' ends a label, and empty names are nothing
        b"---\naliases: mn\n\xff\xfe\n---\n",  # not UTF-8
        b"",
    ],
)
def test_a_header_that_is_not_a_clean_alias_list_gives_no_alias(td, content):
    (td.projects / "Music" / "TODO.md").write_bytes(content)
    assert td.aliases_of(td.projects / "Music") == []
    assert "mn" not in routes(td) and "a:b" not in routes(td)


def test_a_project_whose_list_cannot_be_read_is_skipped_and_the_others_still_delegate(td):
    (td.projects / "Hotel" / "TODO.md").mkdir()  # a directory where the list should be: OSError on open
    (td.projects / "Music" / "TODO.md").write_bytes(b"\xff\xfe\x00")
    front(td, "Library", "aliases: ln")
    out, moved, failed, _ = run(td, "# Current\n\n- [ ] ln: study\n- [ ] keep\n")  # the scan reads every project's header: none of them stops it
    assert moved == {"Library": 1} and not failed and out == "# Current\n\n- [ ] keep\n"


def test_an_alias_longer_than_the_header_window_is_ignored(td):
    front(td, "Music", *[f"k{i}: v" for i in range(td.HEADER_MAX)], "aliases: mn")
    assert td.aliases_of(td.projects / "Music") == []


def test_the_real_script_routes_an_alias_and_names_a_clash_in_a_fake_home(tmp_path):
    home = tmp_path / "home"
    root = home / "Documents" / "Projects"
    for name, key in (("TodoNauta", "aliases: TN"), ("Music", "aliases: tn, mn")):
        (root / name).mkdir(parents=True)
        (root / name / "TODO.md").write_text(f"---\nproject: {name}\n{key}\n---\n\n# Current\n\n# Backlog\n")
    env = {**os.environ, "HOME": str(home)}
    text = "# Current\n\n- [ ] MN: pay\n- [ ] TN: clash\n"
    res = subprocess.run([*T_DELEGATE, "--dry-run"], input=text, capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert "Music (1)" in res.stdout and "(alias 'tn' is claimed by Music and TodoNauta) TN: clash" in res.stdout
    res = subprocess.run(T_DELEGATE, input=text, capture_output=True, text=True, env=env)
    assert res.returncode == 0 and res.stdout == "# Current\n\n- [ ] TN: clash\n" and res.stderr == "delegated 1: Music 1\n"


def test_a_target_list_that_is_not_utf8_keeps_its_task_and_the_others_still_delegate(td):
    """open_texts reads the target's list with s.todo's read_lines: a latin-1 byte is a NotUTF8 (a ValueError) naming the line,
    not a UnicodeDecodeError that aborts the whole run. Its task stays in the list, named in `failed`, like a failed add."""
    (td.projects / "Music" / "TODO.md").write_bytes(b"# Current\n\n- [ ] caf\xe9\n")
    out, moved, failed, _ = run(td, "# Current\n\n- [ ] Music: pay\n- [ ] Library: study\n- [ ] keep\n")
    assert moved == {"Library": 1}
    assert out == "# Current\n\n- [ ] Music: pay\n- [ ] keep\n"
    assert [line for line, _ in failed] == ["- [ ] Music: pay"]
    assert "not valid UTF-8" in failed[0][1] and "line 3" in failed[0][1]
    assert (td.projects / "Music" / "TODO.md").read_bytes() == b"# Current\n\n- [ ] caf\xe9\n"  # left as it is
    assert waiting(td, "Music") == {}


def test_a_task_with_a_unicode_line_separator_is_one_line_when_open_texts_reads_the_list(td):
    """s.todo splits a list at \\n only; splitlines() would cut a task at U+2028 and the dedupe would miss the open task."""
    (td.projects / "Music" / "TODO.md").write_text("# Current\n\n- [ ] pay\N{LINE SEPARATOR}the tax\n", encoding="utf-8")
    assert td.open_texts(td.projects / "Music") == {"pay\N{LINE SEPARATOR}the tax"}
