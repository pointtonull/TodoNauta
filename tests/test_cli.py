"""The package's command: its two names, `python -m todonauta`, bare `tn`, `tn shell zsh` and what importing it costs (ADR-010)."""

import os
import pty
import shutil
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from todonauta import cli
from todonauta.cli import main


def run(*args, stdin=subprocess.DEVNULL, env=None, timeout=60):
    # stdin is never inherited: under a terminal it would be one, and bare `tn` would not be what the test means.
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, stdin=stdin, env=env, timeout=timeout)


def test_tn_and_todonauta_are_one_function():
    scripts = {e.name: e.value for e in entry_points(group="console_scripts") if e.value.startswith("todonauta.")}
    assert scripts == {"tn": "todonauta.cli:main", "todonauta": "todonauta.cli:main"}


@pytest.mark.parametrize("ran_as", ["tn", "todonauta"])
def test_help_says_tn_whichever_name_ran(ran_as, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [f"/somewhere/bin/{ran_as}", "--help"])
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 0
    assert capsys.readouterr().out.startswith("usage: tn ")


def test_python_dash_m_says_tn():
    done = run("-m", "todonauta", "--help")
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage: tn ")


def test_the_help_lists_todo_and_shell():
    out = run("-m", "todonauta", "--help").stdout
    assert " todo " in out and " shell " in out


def test_importing_the_command_loads_no_picker_library():
    # A fresh interpreter: this one has click already, from the picker's tests.
    done = run("-c", "import sys, todonauta.cli; print([m for m in ('click', 'iterm2') if m in sys.modules])")
    assert done.stdout == "[]\n", done.stderr


# ---- bare `tn`: the picker needs a terminal and fzf; without them it fails at once, it never waits (ADR-010) ----------


def test_bare_run_prints_the_help_to_stderr_and_exits_2():
    done = run("-m", "todonauta")
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: tn ")


def fake_fzf(tmp_path):
    """A PATH holding an `fzf` that leaves a marker and then waits: what would run if the guard let it through."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "fzf-ran"
    fzf = bin_dir / "fzf"
    fzf.write_text(f"#!/bin/sh\ntouch {marker}\nsleep 30\n")
    fzf.chmod(0o755)
    return bin_dir, marker


def test_bare_tn_with_stdin_not_a_terminal_does_not_start_fzf(tmp_path):
    bin_dir, marker = fake_fzf(tmp_path)
    done = run("-m", "todonauta", env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}, timeout=15)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: tn ")
    assert not marker.exists()


def test_bare_tn_with_stdin_closed_exits_2():
    # `tn <&-`: sys.stdin is None
    done = run("-c", "import sys; sys.stdin = None; from todonauta.cli import main; sys.exit(main([]))")
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: tn ")


def test_bare_tn_on_a_terminal_without_fzf_exits_2(tmp_path):
    leader, follower = pty.openpty()
    try:
        done = run("-m", "todonauta", stdin=follower, env={**os.environ, "PATH": str(tmp_path)}, timeout=15)
    finally:
        os.close(follower)
        os.close(leader)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: tn ")


class Terminal:
    def isatty(self):
        return True


class Pipe:
    def isatty(self):
        return False


@pytest.fixture()
def picker(monkeypatch):
    """A stand-in for the picker's click group that says it ran: the list of the argv it was handed, once per run."""
    calls = []
    monkeypatch.setattr(cli, "run_picker", lambda argv: calls.append(argv) or 99)
    return calls


@pytest.mark.parametrize(
    ("stdin", "fzf", "starts"),
    [
        (Terminal(), "/usr/local/bin/fzf", True),
        (Terminal(), None, False),
        (Pipe(), "/usr/local/bin/fzf", False),
        (None, "/usr/local/bin/fzf", False),
    ],
    ids=["terminal+fzf", "terminal, no fzf", "pipe+fzf", "no stdin"],
)
def test_bare_tn_starts_the_picker_only_on_a_terminal_with_fzf(stdin, fzf, starts, picker, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(shutil, "which", lambda name: fzf if name == "fzf" else None)
    code = main([])
    if starts:
        assert (code, picker) == (99, [[]])  # whatever the picker returns is the exit status
    else:
        assert (code, picker) == (2, [])
        assert capsys.readouterr().err.startswith("usage: tn ")


def test_a_verb_never_starts_the_picker(picker, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/local/bin/fzf")
    assert main(["shell", "zsh"]) == 0
    assert picker == []
    assert capsys.readouterr().out.startswith("# The zsh function `tn`")


# ---- the project commands: `main` hands them to the picker's click group as they were typed ---------------------------


@pytest.mark.parametrize(
    "argv",
    [["ls"], ["list", "-s", "size"], ["new", "Harbor"], ["open", "Harbor"], ["open", "-w", "split", "Harbor"],
     ["picker-list", "--flip"], ["preview", "Harbor"], ["-w", "split", "open", "Harbor"], ["ls", "--help"]],
)
def test_the_project_commands_go_to_the_picker_without_a_terminal(argv, picker, monkeypatch):
    # They print or open one project: none of them runs fzf, so no guard stands in the way.
    monkeypatch.setattr(sys, "stdin", Pipe())
    assert (main(argv), picker) == (99, [argv])


@pytest.mark.parametrize("argv", [["-w", "split"], ["-wsplit"], ["--where", "window"], ["--where=same"]])
def test_where_alone_is_the_picker_so_the_guard_applies(argv, picker, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/fzf" if name == "fzf" else None)
    monkeypatch.setattr(sys, "stdin", Pipe())
    assert (main(argv), picker) == (2, [])
    assert capsys.readouterr().err.startswith("usage: tn ")
    monkeypatch.setattr(sys, "stdin", Terminal())
    assert (main(argv), picker) == (99, [argv])


def test_the_help_lists_the_project_commands_and_where():
    out = run("-m", "todonauta", "--help").stdout
    assert all(f" {command} " in out or f" {command}\n" in out for command in ("ls", "new", "open"))
    assert "--where WHERE" in out


def test_a_project_command_says_tn_in_its_usage():
    done = run("-m", "todonauta", "ls", "--help")
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("Usage: tn ls ")


def test_the_list_verbs_never_load_click(tmp_path):
    # `tn todo hook` runs on every hook event: the picker's library must stay out of the list's path.
    code = "import sys; from todonauta.cli import main; main(['todo', 'head']); print([m for m in ('click', 'iterm2') if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path,
                          stdin=subprocess.DEVNULL, timeout=60, env={**os.environ, "PTODO_SIMILAR": "off"})
    assert done.stdout.splitlines()[-1] == "[]", done.stderr


# ---- `tn shell zsh`: the function that cds and hands off ----------------------------------------------------------

zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="needs zsh")


def printed_function():
    done = run("-m", "todonauta", "shell", "zsh")
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_shell_zsh_prints_the_function_that_the_package_ships():
    text = printed_function()
    assert text == (Path(cli.__file__).with_name("tn.zsh")).read_text(encoding="utf-8")
    assert "\ntn() {\n" in text and "command tn " in text
    assert "proj()" not in text and "command proj" not in text  # the author's function name stays out


@zsh
def test_the_printed_function_is_valid_zsh(tmp_path):
    source = tmp_path / "tn.zsh"
    source.write_text(printed_function())
    done = subprocess.run(["zsh", "-n", str(source)], capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (0, "")


@pytest.mark.parametrize("shell", ["bash", "fish", ""])
def test_a_shell_without_a_function_is_refused(shell):
    done = run("-m", "todonauta", "shell", shell)
    assert (done.returncode, done.stdout) == (2, "")
    assert "invalid choice" in done.stderr


def stub(path, body):
    path.write_text("#!/bin/zsh\n" + body)
    path.chmod(0o755)


def run_function(tmp_path, editor_script, args="open x", tn_rc=0, editor_args="", env_extra=None, editor_prelude=""):
    """Run `tn <args>` through the printed function, with stubs for the command, the editor and `claude`.

    Returns (exit code, the log of stub calls, the project, what the shell printed). The stub command leaves the project's
    path in TN_CD_FILE for `open`, as the picker does, and logs what it was called with. `env_extra` adds to the shell's
    environment; `editor_prelude` runs in the editor before it logs itself.
    """
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    log = tmp_path / "log"
    state = tmp_path / "state"  # number of editor runs so far
    state.write_text("0")
    stub(
        bin_dir / "tn",
        f'print "tn $* (TN_CD_FILE ${{TN_CD_FILE-unset}} in $PWD)" >> {log}\n'
        f'[[ $1 == open ]] && print -rn {project} > "$TN_CD_FILE"\n'
        f'[[ $1 == todo ]] && print "the head"\nexit {tn_rc}\n',
    )
    # the prompt is the last argument; flags, when there are any, are logged on a line of their own before it
    stub(
        bin_dir / "claude",
        f'(( $# > 1 )) && print "claude flags: ${{(j: :)@[1,-2]}}" >> {log}\n'
        f'print "claude: ${{@[-1]}}" >> {log}\nexit ${{CLAUDE_RC:-0}}\n',
    )
    stub(
        bin_dir / "editor",
        editor_prelude
        + f'n=$(( $(<{state}) + 1 )); print $n > {state}\nprint "editor $n in $PWD" >> {log}\n' + editor_script,
    )
    spy = f'claude() {{ print -r "[$PS1]" >> {tmp_path / "ps1"}; command claude "$@"; }}\n'
    script = f"{spy}{printed_function()}\ntn {args}\nrc=$?\nprint \"shell in $PWD rc=$rc\" >> {log}\nexit $rc\n"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "EDITOR": f"{bin_dir / 'editor'}{editor_args}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        **(env_extra or {}),
    }
    done = subprocess.run(["/bin/zsh", "-f", "-c", script], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    return done.returncode, log.read_text().splitlines(), project.resolve(), done.stdout


def editor_leaves(tmp_path, body):
    """Editor script: `body` runs on the editor's first run only, as nvim's `,mta` leaves a hand-off once."""
    return f"if (( $(<{tmp_path / 'state'}) == 1 )); then {body}; fi\n"


@zsh
def test_function_cds_into_the_project_and_reopens_the_todo_when_claude_exits(tmp_path):
    rc, lines, project, _ = run_function(tmp_path, editor_leaves(tmp_path, 'print "do the task\\nnow" > $TN_HANDOFF_FILE'))
    assert rc == 0
    assert lines[0].startswith("tn open x (TN_CD_FILE /")
    assert lines[1:] == [
        f"editor 1 in {project}",
        "claude: do the task",  # the stub logs the whole prompt: its 2nd line lands on a log line of its own
        "now",
        f"editor 2 in {project}",
        f"shell in {project} rc=0",
    ]


@zsh
def test_function_runs_an_editor_that_has_arguments(tmp_path):
    # EDITOR="nvim -p": zsh does not split an unquoted parameter, so the function has to
    _, lines, project, _ = run_function(tmp_path, "", editor_args=" -p")
    assert lines[1:] == [f"editor 1 in {project}", f"shell in {project} rc=0"]


@zsh
def test_function_never_runs_a_prompt_twice(tmp_path):
    _, lines, project, _ = run_function(tmp_path, editor_leaves(tmp_path, "print one > $TN_HANDOFF_FILE"))
    assert [line for line in lines if line.startswith("claude")] == ["claude: one"]
    assert [line for line in lines if line.startswith("editor")] == [f"editor 1 in {project}", f"editor 2 in {project}"]


@zsh
def test_function_returns_to_the_todo_even_when_claude_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_RC", "130")  # Ctrl-C out of claude
    _, lines, project, _ = run_function(tmp_path, editor_leaves(tmp_path, "print one > $TN_HANDOFF_FILE"))
    assert f"editor 2 in {project}" in lines
    assert lines[-1] == f"shell in {project} rc=0"


@zsh
def test_function_does_not_touch_the_shells_prompt(tmp_path):
    # `local prompt` in zsh is PS1 (a special parameter stays special when local): the task text became the prompt
    _, lines, _, _ = run_function(tmp_path, editor_leaves(tmp_path, "print secret-task > $TN_HANDOFF_FILE"))
    ps1 = (tmp_path / "ps1").read_text().splitlines()
    assert len(ps1) == 1
    assert "secret-task" not in ps1[0]
    assert "claude: secret-task" in lines  # the prompt itself still reached claude


@zsh
def test_function_starts_claude_in_the_mode_and_session_the_editor_left_for_that_launch_only(tmp_path):
    # ,mtp leaves "plan" in TN_HANDOFF_MODE_FILE, a task with a session leaves its id in TN_HANDOFF_RESUME_FILE; the
    # next run leaves neither, so neither may stick to its launch
    state = tmp_path / "state"
    _, lines, project, _ = run_function(
        tmp_path,
        f"n=$(<{state})\n"
        "if (( n == 1 )); then print p > $TN_HANDOFF_FILE; print plan > $TN_HANDOFF_MODE_FILE; print abc-123 > $TN_HANDOFF_RESUME_FILE; fi\n"
        "if (( n == 2 )); then print fresh-task > $TN_HANDOFF_FILE; fi\n",
    )
    assert lines[1:] == [
        f"editor 1 in {project}",
        "claude flags: --permission-mode plan --resume",
        "claude: abc-123",  # the id, never the prompt "p"
        f"editor 2 in {project}",
        "claude: fresh-task",  # no flags line
        f"editor 3 in {project}",
        f"shell in {project} rc=0",
    ]


@zsh
def test_function_without_a_prompt_just_leaves_the_shell_in_the_project(tmp_path):
    _, lines, project, _ = run_function(tmp_path, "")
    assert lines[1:] == [f"editor 1 in {project}", f"shell in {project} rc=0"]


@zsh
def test_function_gives_the_editor_a_mode_and_a_resume_file_and_a_mode_or_id_left_without_a_prompt_starts_nothing(tmp_path):
    # the editor sees the three paths; a mode or an id left without a prompt (a cancelled quit: nvim empties them, but if it did not) starts nothing
    seen = tmp_path / "seen"
    _, lines, project, _ = run_function(
        tmp_path,
        f"[[ -f $TN_HANDOFF_FILE && -f $TN_HANDOFF_MODE_FILE && -f $TN_HANDOFF_RESUME_FILE ]] && print all >> {seen}\n"
        "print plan > $TN_HANDOFF_MODE_FILE\nprint abc-123 > $TN_HANDOFF_RESUME_FILE\n",
    )
    assert seen.read_text() == "all\n"
    assert lines[1:] == [f"editor 1 in {project}", f"shell in {project} rc=0"]


@zsh
def test_function_keeps_a_failed_command_where_it_is(tmp_path):
    rc, lines, _, _ = run_function(tmp_path, "", tn_rc=3)
    assert rc == 3
    assert lines[-1] == f"shell in {tmp_path.resolve()} rc=3"  # the stub also left the path: a failure still means no cd
    assert not [line for line in lines if line.startswith("editor")]


IN_ITERM2 = {"ITERM_SESSION_ID": "w0t1p0:3A9D040D-6AD5-4841-BE36-6B7051C3374F"}


def until_logged(log, prefix, seconds=10.0):
    """The tab writes run in the background: the log lines once one starts with `prefix`, or as they are at the end."""
    import time

    deadline = time.monotonic() + seconds
    while True:
        lines = log.read_text().splitlines() if log.exists() else []
        if any(line.startswith(prefix) for line in lines) or time.monotonic() > deadline:
            return lines


def editor_waits_for(tmp_path, prefix):
    """Editor prelude: wait (up to 10 s) for a log line, so a background write started before the editor is logged first."""
    return f"for i in {{1..200}}; do grep -q '^{prefix}' {tmp_path / 'log'} 2>/dev/null && break; sleep 0.05; done\n"


@zsh
def test_function_marks_the_tab_idle_in_the_project_and_working_once_it_is_left(tmp_path):
    _, _, project, _ = run_function(tmp_path, editor_leaves(tmp_path, "print one > $TN_HANDOFF_FILE"),
                                    env_extra=IN_ITERM2, editor_prelude=editor_waits_for(tmp_path, "tn tab idle"))
    lines = until_logged(tmp_path / "log", "tn tab working")
    steps = [line.replace(" (TN_CD_FILE unset", "") for line in lines if not line.startswith(("tn open", "shell in"))]
    assert steps == [f"tn tab idle in {project})", f"editor 1 in {project}", "claude: one", f"editor 2 in {project}",
                     f"tn tab working in {project})"]


@zsh
@pytest.mark.parametrize("env_extra, tn_rc", [(None, 0), (IN_ITERM2, 3)], ids=["not in iTerm2", "no project opened"])
def test_function_marks_no_tab_outside_iterm2_or_when_no_project_opens(tmp_path, env_extra, tn_rc):
    import time

    run_function(tmp_path, "", tn_rc=tn_rc, env_extra=env_extra)
    time.sleep(0.5)  # a write would have been started before the function returned
    assert not [line for line in (tmp_path / "log").read_text().splitlines() if line.startswith("tn tab")]


@zsh
@pytest.mark.parametrize("args", ["todo head", "shell zsh"])
def test_function_passes_the_list_and_the_printer_straight_through(tmp_path, args):
    # no cd file, no editor loop: the output and the exit status are the command's own
    rc, lines, _, out = run_function(tmp_path, "", args=args, tn_rc=4)
    assert rc == 4
    assert lines == [f"tn {args} (TN_CD_FILE unset in {tmp_path.resolve()})", f"shell in {tmp_path.resolve()} rc=4"]
    assert out == ("the head\n" if args == "todo head" else "")
