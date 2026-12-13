"""The two optional tools of `tn todo`, `sorter` and `local_llm` (ADR-063's amendment of 2026-12-09).

The package names no tool of the author's: each is a command that config.toml gives, and unset means off. The carried suites prove
how a tool is run (they set the module's seam); this file proves what `config.toml` does end to end, through `tn todo`.
"""

import os
import subprocess
import sys
import time

import pytest

LIST = "# Current\n\n- [-] a: one\n\n# Backlog\n\n- [ ] b: two\n- [ ] c: three\n"

SORTER = f"""#!{sys.executable}
import sys
args = sys.argv[1:]
with open(sys.argv[0] + ".log", "a") as log:
    log.write(" ".join(args) + "\\n")
if args[0] == "--record":
    print("recorded", len(open(args[1]).read().splitlines()), "line(s)", file=sys.stderr)  # the real one reports on stderr
else:
    src, dst = args[-1], args[args.index("-o") + 1]
    lines = open(src).read().splitlines()
    open(dst, "w").write("\\n".join(reversed(lines)) + "\\n")
"""

WAITING_SORTER = f"""#!{sys.executable}
import os, sys, time
args = sys.argv[1:]
with open(sys.argv[0] + ".log", "a") as log:
    log.write(" ".join(args) + "\\n")
while not os.path.exists(os.path.join(os.path.dirname(sys.argv[0]), "go")):  # the user, still comparing pairs
    time.sleep(0.05)
src, dst = args[-1], args[args.index("-o") + 1]
lines = open(src).read().splitlines()
open(dst, "w").write("\\n".join(reversed(lines)) + "\\n")
"""

LOCAL_LLM = f"""#!{sys.executable}
import sys
with open(sys.argv[0] + ".log", "a") as log:
    log.write(" ".join(sys.argv[1:3]) + " " + sys.argv[3][:12] + "\\n")
sys.stdin.read()
print("ANSWER: NONE")
"""


@pytest.fixture()
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


@pytest.fixture()
def project(home):
    folder = home / "proj"
    folder.mkdir()
    (folder / "TODO.md").write_text(LIST)
    return folder


def make_tool(home, name, body):
    path = home / name
    path.write_text(body)
    path.chmod(0o755)
    return path


def configure(home, **tools):
    path = home / ".config" / "todonauta" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f'{key} = "{value}"\n' for key, value in tools.items()), encoding="utf-8")


def todo_env(home, similar="off"):
    env = {key: value for key, value in os.environ.items() if key != "XDG_CONFIG_HOME"}
    env.update(HOME=str(home), PTODO_STATE_DIR=str(home / "state"), PTODO_SIMILAR=similar)
    return env


def tn_todo(home, project, *args, similar="off"):
    return subprocess.run(
        [sys.executable, "-m", "todonauta", "todo", *args], cwd=project, env=todo_env(home, similar), capture_output=True, text=True, timeout=120
    )


def start_tn_todo(home, project, *args):
    """`tn todo ARGS` left running: for a command that waits (a sort whose sorter waits for the user)."""
    return subprocess.Popen(
        [sys.executable, "-m", "todonauta", "todo", *args], cwd=project, env=todo_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def test_sort_is_refused_and_says_how_to_set_a_sorter_when_none_is_configured(home, project):
    done = tn_todo(home, project, "sort")
    assert done.returncode == 1
    assert "no sorter: set `sorter` in" in done.stderr and "config.toml" in done.stderr
    assert (project / "TODO.md").read_text() == LIST  # not even fmt ran


def test_add_sorted_adds_and_keeps_quiet_when_no_sorter_is_configured(home, project):
    done = tn_todo(home, project, "add", "--sorted", "x: first", "y: second")
    assert done.returncode == 0, done.stderr
    assert "order kept" not in done.stdout and "warning" not in done.stderr
    text = (project / "TODO.md").read_text()
    assert text.index("x: first") < text.index("y: second")


def test_a_configured_sorter_ranks_for_sort_and_records_the_order_for_add_sorted(home, project):
    sorter = make_tool(home, "my-sorter", SORTER)
    configure(home, sorter="~/my-sorter")
    done = tn_todo(home, project, "add", "--sorted", "x: first", "y: second")
    assert done.returncode == 0, done.stderr
    assert "order kept for sort: my-sorter recorded 2 line(s)" in done.stdout
    done = tn_todo(home, project, "sort")
    assert done.returncode == 0, done.stderr
    log = (home / "my-sorter.log").read_text().splitlines()
    assert log[0].startswith("--record ")
    assert log[1].startswith("-l tasks --limit ") and " --top-only --shards 4 -o " in log[1]  # ADR-214: in 4 pieces
    backlog = (project / "TODO.md").read_text().split("# Backlog")[1]
    assert backlog.index("c: three") < backlog.index("b: two")  # the fake reverses what it is given
    assert sorter.exists()


def test_a_second_sort_of_the_list_is_refused_while_the_first_waits_and_runs_once_it_is_done(home, project):
    make_tool(home, "my-sorter", WAITING_SORTER)
    configure(home, sorter="~/my-sorter")
    (project / "todo.d").mkdir()
    (project / "todo.d" / "waiting.md").write_text("- [ ] d: from elsewhere\n")
    log = home / "my-sorter.log"
    first = start_tn_todo(home, project, "sort")
    try:
        for _ in range(600):  # the first sort holds the lock and has started its sorter
            if log.exists() or first.poll() is not None:
                break
            time.sleep(0.05)
        assert first.poll() is None and log.exists()
        done = tn_todo(home, project, "sort", "Backlog")  # a section too: it spoils the first one's write all the same
        assert done.returncode == 1 and f"(pid {first.pid})" in done.stderr and "nothing was written" in done.stderr
        assert len(log.read_text().splitlines()) == 1  # no second sorter was started
        assert not list(project.glob("TODO.md*.tmp")) and [f.name for f in project.iterdir() if "lock" in f.name] == []
    finally:
        (home / "go").write_text("")  # the user is done comparing
        out, err = first.communicate(timeout=60)
    assert first.returncode == 0, err
    assert "imported 1 task(s)" in out  # the first sort went on and imported the inbox
    again = tn_todo(home, project, "sort")
    assert again.returncode == 0, again.stderr
    assert len(log.read_text().splitlines()) == 2


def test_a_sorter_that_cannot_be_run_stops_sort_and_only_warns_on_add_sorted(home, project):
    configure(home, sorter="~/missing-sorter")
    done = tn_todo(home, project, "add", "--sorted", "x: first", "y: second")
    assert done.returncode == 0
    assert "the tasks were added, but their order was not kept for `sort`" in done.stderr
    done = tn_todo(home, project, "sort")
    assert done.returncode == 1 and "missing-sorter" in done.stderr


def test_a_broken_config_is_named_by_sort_and_stops_add_before_it_writes(home, project):
    configure(home, sorter="my-sorter")  # not absolute, not `~/`
    done = tn_todo(home, project, "sort")
    assert done.returncode == 1 and "sorter must be an absolute path" in done.stderr
    done = tn_todo(home, project, "add", "--sorted", "x: first", "y: second")
    assert done.returncode == 1 and "config.toml: sorter must be an absolute path" in done.stderr
    assert (project / "TODO.md").read_text() == LIST


def test_the_local_model_is_asked_only_when_config_names_it(home, project):
    done = tn_todo(home, project, "add", "x: brand new work", similar="local")
    assert done.returncode == 0, done.stderr
    assert "no local model: `local_llm` is not set in config.toml" in done.stderr
    make_tool(home, "my-llm", LOCAL_LLM)
    configure(home, local_llm="~/my-llm")
    done = tn_todo(home, project, "add", "y: other new work", similar="local")
    assert done.returncode == 0, done.stderr
    assert "no local model" not in done.stderr
    assert (home / "my-llm.log").read_text().startswith("ask --backend local")
    assert "y: other new work" in (project / "TODO.md").read_text()
