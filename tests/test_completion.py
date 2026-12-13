"""Tab completion for zsh: `_TN_COMPLETE=zsh_complete tn` prints what the Tab key offers, and `tn shell zsh` registers `_tn` (ADR-010).

The command is run as zsh's `_tn` runs it, in a child process: the first word, the verbs of `tn todo` and the picker's words
(project names, `-w` and `--sort` values) are checked by what is printed. Pressing Tab in a real zsh is not tested here: it needs
a pty and waits on timing (it was done by hand, with compinit and `eval "$(tn shell zsh)"`).
"""

import os
import pty
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from todonauta import cli, completion, todo

zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="needs zsh")


@pytest.fixture()
def home(tmp_path):
    """A home with three projects, read by the picker through its own config.toml: never the author's projects."""
    folder = tmp_path / "home"
    projects = folder / "Documents" / "Projects"
    for name in ("TodoNauta", "Automate", "Toml"):
        (projects / name).mkdir(parents=True)
    (projects / "a-file").write_text("not a project")
    return folder


def complete(home, line, stdin=subprocess.DEVNULL, env=None):
    """Run `tn` as `_tn` does for `line` (the cursor at its end): (exit code, [(value, help)], stderr)."""
    words = line.split()
    cword = len(words) if line.endswith(" ") else len(words) - 1
    env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), **(env or {})}
    env.update(COMP_WORDS=line, COMP_CWORD=str(cword), _TN_COMPLETE="zsh_complete")
    done = subprocess.run([sys.executable, "-m", "todonauta"], capture_output=True, text=True, stdin=stdin, env=env, timeout=60)
    lines = done.stdout.splitlines()
    assert len(lines) % 3 == 0, done.stdout  # type, value, help: three lines an item
    triplets = [lines[i : i + 3] for i in range(0, len(lines), 3)]
    assert {kind for kind, _, _ in triplets} <= {"plain"}
    return done.returncode, [(value, help_text) for _, value, help_text in triplets], done.stderr


def values(home, line, **kwargs):
    code, items, err = complete(home, line, **kwargs)
    assert (code, err) == (0, ""), err
    return [value for value, _ in items]


# ---- what is offered -----------------------------------------------------------------------------------------------


def test_the_first_word_offers_the_commands_with_their_help(home):
    code, items, err = complete(home, "tn ")
    assert (code, err) == (0, "")
    assert [value for value, _ in items] == ["ls", "new", "open", "todo", "ask", "fausti", "close", "tab", "stats", "review-gate", "shell"]
    assert all(help_text not in ("", "_") for _, help_text in items)  # `_` would mean none: the help is what zsh shows
    shown = cli.build_parser().format_help()
    assert all(value in shown for value, _ in items)  # the same commands as `tn --help`, whose parser the list is read from


def test_the_hidden_commands_and_the_alias_are_not_offered(home):
    offered = values(home, "tn ")
    assert not {"list", "picker-list", "preview"} & set(offered)


def test_the_first_word_is_filtered_by_what_is_typed(home):
    assert values(home, "tn t") == ["todo", "tab"]
    assert values(home, "tn zz") == []


def test_todo_offers_every_verb_of_the_list(home):
    offered = values(home, "tn todo ")
    assert set(offered) == set(todo.COMMANDS)  # a verb added to `s.todo` is offered with no edit here
    assert len(offered) == len(set(offered))


def test_a_verb_is_filtered_by_what_is_typed(home):
    assert values(home, "tn todo st") == ["start"]
    assert values(home, "tn todo s")[:2] == ["start", "sort"]
    _, items, _ = complete(home, "tn todo st")
    assert items[0][1].startswith("mark a task in progress")


def test_nothing_is_offered_after_a_verb_or_an_unknown_word(home):
    assert values(home, "tn todo add ") == []
    assert values(home, "tn xyz ") == []
    assert values(home, "tn shell ") == []


def test_open_offers_the_project_folders_whatever_the_case(home):
    assert values(home, "tn open ") == ["Automate", "TodoNauta", "Toml"]  # the file beside them is not one
    assert values(home, "tn open to") == ["TodoNauta", "Toml"]
    assert values(home, "tn open TOD") == ["TodoNauta"]
    assert values(home, "tn -w split open au") == ["Automate"]  # the group's option first, as the picker allows


def test_the_options_of_the_picker_are_offered(home):
    assert set(values(home, "tn -")) >= {"-w", "--where", "--help"}
    assert values(home, "tn -w ") == ["split", "window", "same"]
    assert values(home, "tn ls --sort t") == ["touched"]


def test_an_open_quote_offers_nothing_and_is_no_error(home):
    assert values(home, 'tn todo "st') == []  # exit 0 and no traceback: values() checks both


# ---- the first thing `main` does -----------------------------------------------------------------------------------


def test_zsh_running_tn_on_a_terminal_never_opens_the_picker(home, tmp_path):
    """zsh runs `tn` with no arguments and its own terminal as stdin: without the check first, that is bare `tn`, the picker."""
    marker = tmp_path / "fzf-ran"
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "fzf").write_text(f"#!/bin/sh\ntouch {marker}\nexit 130\n")
    (fake / "fzf").chmod(0o755)
    leader, follower = pty.openpty()
    try:
        code, items, err = complete(home, "tn ", stdin=follower, env={"PATH": f"{fake}:{os.environ['PATH']}"})
    finally:
        os.close(leader)
        os.close(follower)
    assert (code, err) == (0, "")
    assert [value for value, _ in items][:3] == ["ls", "new", "open"]
    assert not marker.exists()


def test_the_variable_set_to_anything_else_is_not_a_completion(home):
    """Click's own `zsh_source` (and any other value) is not ours: bare `tn` with no terminal prints its help, exit 2."""
    env = {**os.environ, "HOME": str(home), "_TN_COMPLETE": "zsh_source"}
    done = subprocess.run([sys.executable, "-m", "todonauta"], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=60)
    assert done.returncode == 2 and done.stdout == ""
    assert done.stderr.startswith("usage: tn ")


def test_the_subcommands_of_a_parser_are_what_its_help_lists():
    parser = cli.build_parser()
    names = [name for name, _ in completion.subcommands(parser)]
    help_text = parser.format_help()
    assert names and all(f"  {name}" in help_text for name in names)
    assert completion.subcommands(todo.build_parser())[0][0] == "init"


# ---- the zsh side --------------------------------------------------------------------------------------------------


def printed():
    done = subprocess.run([sys.executable, "-m", "todonauta", "shell", "zsh"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@zsh
def test_the_printed_text_loads_without_compinit(tmp_path):
    """`compdef` is not there before compinit: the registration is skipped, the function still loads, nothing is printed."""
    source = tmp_path / "tn.zsh"
    source.write_text(printed())
    done = subprocess.run(["zsh", "-f", "-c", f"source {source}; print loaded; whence -w _tn tn"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == ["loaded", "_tn: function", "tn: function"]


@zsh
def test_the_printed_text_registers_the_completion_when_compinit_has_run(tmp_path):
    source = tmp_path / "tn.zsh"
    source.write_text(printed())
    script = f"autoload -Uz compinit && compinit -u -d {tmp_path / 'zcompdump'}; source {source}; print -r -- $_comps[tn]"
    done = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True, timeout=60, env={**os.environ, "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "_tn"


def test_the_completion_function_runs_the_command_not_the_shell_function():
    text = printed()
    line = next(line for line in text.splitlines() if "_TN_COMPLETE=zsh_complete tn" in line and "response=" in line)
    assert "env " in line  # `env` has no functions: `tn` here is the program, not the `tn()` above it
    assert "proj()" not in text and "_proj" not in text  # the author's function and completion names stay out of the package's text
    assert Path(cli.__file__).with_name("tn.zsh").read_text(encoding="utf-8") == text
