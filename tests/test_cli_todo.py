"""`tn todo <verb>`: the 24 `s.todo` verbs under the package's command, and the hook's import cost (ADR-010).

The behaviour of each verb is proved by the carried suites (`tests/test_s_todo.py`, `tests/test_t_delegate.py`, see CLAUDE.md for how
to run them against the package); this file checks what `tn` itself adds: the dispatch, the bare form, the exit codes, the
hook's imports.
"""

import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from todonauta import todo

VERBS = [
    "init", "list", "head", "add", "import", "delegate", "start", "claude", "done", "drop", "moved", "block",
    "edit", "up-next", "fmt", "prune", "archive", "rotate", "fold", "sort", "title", "session", "sweep", "hook",
]  # fmt: skip

LIST = "# Current\n\n- [-] a: one\n- [ ] b: two\n\n# Backlog\n\n- [ ] c: three\n"


@pytest.fixture()
def project(tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    (folder / "TODO.md").write_text(LIST)
    return folder


@pytest.fixture()
def env(tmp_path):
    """A home and a state dir of its own, and no call to a model: nothing here may touch the author's lists or `claude`."""
    return {**os.environ, "HOME": str(tmp_path), "PTODO_STATE_DIR": str(tmp_path / "state"), "PTODO_SIMILAR": "off"}


def tn_todo(*args, cwd, env, stdin=""):
    return subprocess.run(
        [sys.executable, "-m", "todonauta", "todo", *args], cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=60
    )


def test_the_verbs_are_the_24_of_s_todo(project, env):
    done = tn_todo("--help", cwd=project, env=env)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage: tn todo [-h] VERB ...\n")
    section = done.stdout.split("\nverbs:\n")[1].split("\n\n")[0]
    # a verb's line is indented 4 spaces; a wrapped help line, more
    listed = [line.split()[0] for line in section.splitlines() if line.startswith("    ") and line[4] != " "]
    assert listed == VERBS


def test_bare_tn_todo_prints_the_head_of_the_list(project, env):
    bare, head = tn_todo(cwd=project, env=env), tn_todo("head", cwd=project, env=env)
    assert (bare.returncode, bare.stderr) == (0, "")
    assert bare.stdout == head.stdout
    assert bare.stdout.splitlines() == [
        "proj: 1 in progress · 2 open · 0 done",
        "  1. [-] a: one",
        "  2. [ ] b: two",
        "  3. [ ] c: three",
    ]


def test_bare_tn_todo_never_reads_stdin_for_the_picker(project, env):
    # `tn todo` is not the picker: with no terminal and no fzf it still answers
    assert tn_todo(cwd=project, env={**env, "PATH": "/usr/bin:/bin"}).returncode == 0


def test_a_verb_gets_its_arguments_untouched(project, env):
    # `--` and an option-like text reach the verb: the top-level parser never sees them
    done = tn_todo("add", "--", "--odd: starts like an option", cwd=project, env=env)
    assert done.returncode == 0, done.stderr
    assert "- [ ] --odd: starts like an option" in (project / "TODO.md").read_text()


def test_a_verb_that_fails_exits_1_and_says_why(project, env):
    done = tn_todo("done", "nothing like this", cwd=project, env=env)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith("tn todo: ")  # the command the user typed, not the author's `s.todo`
    assert (project / "TODO.md").read_text() == LIST


def test_an_unknown_verb_is_a_usage_error(project, env):
    done = tn_todo("nonsense", cwd=project, env=env)
    assert done.returncode == 2
    assert "usage: tn todo " in done.stderr and "invalid choice: 'nonsense'" in done.stderr


# ---- the text names the command the user has: `tn todo`, never the author's `s.todo` ---------------------------------------


def test_no_message_in_todo_py_hard_codes_s_todo():
    """Docstrings and comments may name the tool it was carried from; a string a user or a session reads says `PROG`."""
    tree = ast.parse(Path(todo.__file__).read_text(encoding="utf-8"))
    exempt = set()  # the docstrings, and the line that defines PROG
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                exempt.add(id(node.body[0].value))
        elif isinstance(node, ast.Assign) and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["PROG"]:
            exempt.update(id(part) for part in ast.walk(node.value))
    found = [
        (node.lineno, node.value[:60])
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "s.todo" in node.value and id(node) not in exempt
    ]
    assert found == [], "a string that names the command says `{PROG}` (todo.py), so a `tn` user reads `tn todo`"


def test_the_package_names_itself_tn_todo_and_a_copy_called_s_todo_keeps_its_name(tmp_path):
    assert todo.PROG == "tn todo"
    copy = tmp_path / "s.todo"
    shutil.copy(todo.__file__, copy)
    loader = SourceFileLoader("s_todo_copy", str(copy))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    assert module.PROG == "s.todo"


def test_the_head_says_which_command_merges_the_waiting_tasks(project, env):
    (project / "todo.d").mkdir()
    (project / "todo.d" / "x.md").write_text("- [ ] d: waiting\n")
    done = tn_todo("head", cwd=project, env=env)
    assert "+ 1 waiting in todo.d/ (tn todo import)" in done.stdout and "s.todo" not in done.stdout


def test_a_refusal_to_write_a_list_with_a_note_names_tn_todo(project, env):
    (project / "TODO.md").write_text(LIST + "  a note\n")
    done = tn_todo("add", "e: four", cwd=project, env=env)
    assert done.returncode == 1 and done.stderr.startswith("tn todo: ") and "s.todo" not in done.stderr
    head = tn_todo("head", cwd=project, env=env)
    assert "tn todo refuses to write until fixed" in head.stdout


def test_sorted_with_one_task_says_how_to_call_it_with_tn_todo(project, env):
    done = tn_todo("add", "--sorted", "e: four", cwd=project, env=env)
    assert done.returncode == 1
    assert '`tn todo add --sorted "area: first" "area: second"`' in done.stderr and "s.todo" not in done.stderr


def test_a_missing_list_says_tn_todo_init_creates_one(tmp_path, env):
    empty = tmp_path / "nowhere"
    empty.mkdir()
    done = tn_todo("head", cwd=empty, env=env)
    assert done.returncode == 1 and "(tn todo init creates one)" in done.stderr


def test_what_a_session_is_told_to_run_is_tn_todo():
    hints = [todo.explore_hint("x: explore +"), todo.comb_hint(), todo.review_brief("x: one")]
    for text in [*hints, todo.ready_hint()]:
        assert "s.todo" not in text
    assert 'tn todo add --sorted "area: first"' in todo.ready_hint()
    assert 'tn todo add --sorted "area: first"' in hints[0] and "`tn todo done`" in hints[0]
    assert '`tn todo done "<text>"`' in hints[1] and '`tn todo moved "<text>" --to WHERE`' in hints[1]
    assert "never\n   run tn todo." in hints[2] and "run `tn todo done --reviewed '<its VERDICT line>' 'x: one'`" in hints[2]


def test_the_head_verb_works_through_the_installed_names_too(project, env):
    # `todonauta todo` is the same main (ADR-010); run it as the module, as the script would
    done = subprocess.run(
        [sys.executable, "-c", "import sys; from todonauta.cli import main; sys.argv[0] = 'todonauta'; sys.exit(main(['todo']))"],
        cwd=project, env=env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0 and done.stdout.startswith("proj: 1 in progress")


# ---- claude: nvim's ,mtA from a terminal (ADR-058) --------------------------------------------------------------------

FAKE_CLAUDE = """#!/bin/sh
pwd > "$CLAUDE_LOG"
for arg in "$@"; do printf '%s\\0' "$arg"; done >> "$CLAUDE_LOG"
"""


def test_claude_starts_the_task_and_the_hook_makes_the_new_session_its_owner(project, env, tmp_path):
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    (fakes / "claude").write_text(FAKE_CLAUDE)
    (fakes / "claude").chmod(0o755)
    log = tmp_path / "claude.log"
    (project / "sub").mkdir()
    run_env = {**env, "PATH": f"{fakes}:{env['PATH']}", "CLAUDE_LOG": str(log)}
    primary, replica = os.openpty()  # a real terminal on stdin: the verb refuses a pipe
    try:
        done = subprocess.run(
            [sys.executable, "-m", "todonauta", "todo", "claude", "b: two"],
            cwd=project / "sub", env=run_env, stdin=replica, capture_output=True, text=True, timeout=60,
        )  # fmt: skip
    finally:
        os.close(primary)
        os.close(replica)
    assert (done.returncode, done.stdout, done.stderr) == (0, "started: b: two\n", "")
    assert "- [-] b: two" in (project / "TODO.md").read_text()
    cwd, *argv = log.read_text().split("\n", 1)
    prompt = argv[0].rstrip("\0")
    assert os.path.realpath(cwd) == os.path.realpath(project)  # the list's folder, where `session` finds it again
    assert prompt.startswith("Work on this task from TODO.md") and prompt.endswith("\n\n- [-] b: two")
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(project), "prompt": prompt}
    assert tn_todo("hook", cwd=project, env=env, stdin=json.dumps(event)).returncode == 0
    assert (tmp_path / "state" / "sessions" / "s1.task").read_text() == "b: two\nown\n"  # owned: its close marks [b]


def test_claude_refuses_a_pipe_and_writes_nothing(project, env):
    done = tn_todo("claude", cwd=project, env=env)
    assert done.returncode == 1 and "needs a terminal" in done.stderr
    assert (project / "TODO.md").read_text() == LIST


# ---- the hook: it runs on every hook event, so it imports nothing of the picker ---------------------------------------

PICKER_LIBRARIES = ("click", "iterm2", "fzf", "pyfzf", "iterfzf")

HOOK_PROBE = """
import io, json, sys
from todonauta.cli import main
sys.stdin = io.StringIO(json.dumps(EVENT))
code = main(["todo", "hook"])
sys.stdout.flush()
print(json.dumps({"code": code, "picker": sorted(m for m in sys.modules if m.split(".")[0] in PICKER)}), file=sys.stderr)
"""


def run_hook(event, project, env):
    probe = f"EVENT = {event!r}\nPICKER = {PICKER_LIBRARIES!r}\n{HOOK_PROBE}"
    done = subprocess.run([sys.executable, "-c", probe], cwd=project, env=env, capture_output=True, text=True, timeout=60)
    return done.stdout, json.loads(done.stderr.splitlines()[-1])


@pytest.mark.parametrize("event_name", ["SessionStart", "UserPromptSubmit"])
def test_the_hook_answers_with_the_head_and_imports_no_picker_library(event_name, project, env):
    event = {"hook_event_name": event_name, "session_id": "s1", "cwd": str(project), "source": "startup", "prompt": "go"}
    out, probe = run_hook(event, project, env)
    assert probe == {"code": 0, "picker": []}
    answer = json.loads(out)
    assert "a: one" in answer["hookSpecificOutput"]["additionalContext"]


def test_the_hook_survives_what_is_not_json(project, env):
    # a hook never fails a session: the answer is empty and the exit status 0
    done = tn_todo("hook", cwd=project, env=env, stdin="not json")
    assert (done.returncode, done.stdout) == (0, "")
