"""The Claude Code plugin shipped in the package (`src/todonauta/claude/`, TodoNauta ADR-059) and the repo's marketplace.

The plugin's hooks run `tn todo hook` by its long name, `todonauta todo hook`; these tests check the manifests agree with the package and with the events
`handle_hook` answers, and run the hook command line itself through `sh -c` with a fake `tn`.
"""

import json
import os
import stat
import subprocess
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

from todonauta import todo

REPO = Path(__file__).resolve().parent.parent
PLUGIN = files("todonauta").joinpath("claude")
EVENTS = {"SessionStart", "UserPromptSubmit", "SessionEnd"}  # what `tn todo hook` answers
GATE_EVENT = "PreToolUse"  # what `tn review-gate` answers (ADR-068)


def load(name):
    return json.loads(PLUGIN.joinpath(name).read_text(encoding="utf-8"))


def hook_commands():
    return {event: [h for group in groups for h in group["hooks"]] for event, groups in load("hooks/hooks.json")["hooks"].items()}


def test_the_manifest_carries_the_package_name_and_version():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    manifest = load(".claude-plugin/plugin.json")
    assert (manifest["name"], manifest["version"]) == (project["name"], project["version"])


def test_the_hooks_are_the_three_events_the_handler_answers_and_the_gates_pre_tool_use():
    assert set(hook_commands()) == EVENTS | {GATE_EVENT}


def test_the_review_gate_checks_bash_and_monitor_calls_with_the_timeout_its_time_budget_needs():
    from todonauta import review_gate

    (group,) = load("hooks/hooks.json")["hooks"][GATE_EVENT]
    assert group["matcher"] == "Bash|Monitor"  # a gate on Bash alone is skipped by Monitor; no tool of the author's is named
    assert set(group["matcher"].split("|")) == set(review_gate.RUNS_SHELL)
    (hook,) = group["hooks"]
    assert hook["type"] == "command"
    assert hook["command"].endswith("exec todonauta review-gate")  # the long name, like the todo hook
    assert hook["timeout"] > review_gate.BUDGET  # a hook that times out lets the command run


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_each_event_runs_todo_hook_with_a_timeout_above_the_session_end_default(event):
    (hook,) = hook_commands()[event]
    assert hook["type"] == "command"
    assert hook["command"].endswith("exec todonauta todo hook")  # the long name: a foreign `tn` may come first on PATH
    assert hook["timeout"] >= 10  # SessionEnd hooks get 1.5 s without one, too short to write TODO.md


def test_the_handler_ignores_an_event_the_plugin_does_not_register(tmp_path):
    (tmp_path / "TODO.md").write_text("# Current\n\n- [ ] a task\n")
    assert todo.handle_hook({"hook_event_name": "FileChanged", "cwd": str(tmp_path), "session_id": "x"}) is None


def test_the_marketplace_lists_the_plugin_at_its_folder():
    market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    (entry,) = market["plugins"]
    assert entry["name"] == load(".claude-plugin/plugin.json")["name"]
    assert (REPO / entry["source"]).resolve() == (REPO / "src" / "todonauta" / "claude").resolve()


def test_the_plugin_ships_the_session_commands():
    shipped = {f.name for f in PLUGIN.joinpath("commands").iterdir() if f.name.endswith(".md")}  # not a Finder .DS_Store
    assert shipped == {"done.md", "block.md", "drop.md"}


def test_no_person_in_the_public_manifests():
    for text in (PLUGIN.joinpath(".claude-plugin/plugin.json").read_text(), (REPO / ".claude-plugin/marketplace.json").read_text()):
        assert "@" not in text
        assert '"author"' not in text


def run_hook_line(path_dirs, stdin, event="SessionStart"):
    (command,) = {h["command"] for h in hook_commands()[event]}
    env = {"PATH": os.pathsep.join(map(str, path_dirs)), "HOME": os.environ.get("HOME", "/")}
    return subprocess.run(["/bin/sh", "-c", command], input=stdin, env=env, capture_output=True, text=True, timeout=10)


def test_without_the_command_on_path_the_hook_says_nothing_and_exits_0(tmp_path):
    run = run_hook_line([tmp_path, "/usr/bin", "/bin"], '{"hook_event_name": "SessionStart"}')
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")


def test_with_the_command_on_path_the_hook_hands_it_the_payload_and_its_answer(tmp_path):
    fake = tmp_path / "todonauta"
    fake.write_text('#!/bin/sh\nprintf "args: %s\\n" "$*"\ncat\nexit 3\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    run = run_hook_line([tmp_path, "/usr/bin", "/bin"], '{"hook_event_name": "SessionStart"}')
    assert run.stdout == 'args: todo hook\n{"hook_event_name": "SessionStart"}'
    assert run.returncode == 3  # exec: tn's own exit status, not the guard's


# ---- the review gate's PreToolUse line -------------------------------------------------------------------------------


def test_without_the_command_on_path_the_gate_lets_every_call_through(tmp_path):
    run = run_hook_line([tmp_path, "/usr/bin", "/bin"], '{"tool_name": "Bash"}', event=GATE_EVENT)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")


def test_with_the_command_on_path_the_gate_line_runs_review_gate_with_the_payload(tmp_path):
    fake = tmp_path / "todonauta"
    fake.write_text('#!/bin/sh\nprintf "args: %s\\n" "$*"\ncat\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    run = run_hook_line([tmp_path, "/usr/bin", "/bin"], '{"tool_name": "Bash"}', event=GATE_EVENT)
    assert run.stdout == 'args: review-gate\n{"tool_name": "Bash"}'
