"""`tn review-gate`, the plugin's PreToolUse hook (`todonauta.review_gate`, TodoNauta ADR-029 and ADR-068), through the command.

The long suite of what the gate reads and denies is `tests/test_h_review_gate.py`, the author's hook's own tests, which run on the package's
module. This file checks the command, the hook's JSON, where it logs, that it agrees with the brief `tn todo done` prints, and that it names
no tool of the author's.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from todonauta import review_gate, todo

TASK = "cli: review gate: carry it into the package as a plugin hook"
HOLDS = "VERDICT: HOLDS - the tests pass and the hook is registered"
CLAIM = f"tn todo done --reviewed '{HOLDS}' '{TASK}'"
PLAIN = "tn todo done 'cli: some other task'"


@pytest.fixture()
def state(tmp_path):
    return tmp_path / "state"


def run(state, *args, stdin=None):
    env = {key: value for key, value in os.environ.items() if key not in ("REVIEW_GATE", "XDG_CONFIG_HOME")}  # the config is the one under HOME, not the developer's
    env.update(XDG_STATE_HOME=str(state), HOME=str(state.parent))
    return subprocess.run(
        [sys.executable, "-m", "todonauta", "review-gate", *args], input=stdin, env=env, capture_output=True, text=True, timeout=60
    )


def call(command, transcript=None, tool="Bash"):
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}, "transcript_path": transcript, "session_id": "s1"})


def transcript(tmp_path, *rows):
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def foreground_reviewer(task=TASK, report=HOLDS):
    """The two rows of a reviewer that ran in the foreground: the Agent call built from the brief, and its tool result."""
    launch = {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Agent", "input": {"subagent_type": "general-purpose", "prompt": todo.review_brief(task)}}]},
    }  # fmt: skip
    result = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": f"I looked.\n{report}"}]}]},
    }  # fmt: skip
    return launch, result


# ---- the command ------------------------------------------------------------------------------------------------------


def test_check_denies_a_claim_that_no_reviewer_backs_and_exits_1(state):
    done = run(state, "--check", CLAIM)
    assert done.returncode == 1
    assert done.stdout.startswith("deny: tn review-gate ") and "cannot read this session's transcript" in done.stdout


def test_check_allows_a_command_that_is_no_claim_and_a_plain_done(state):
    for command in ("ls -la", "tn todo list", PLAIN):
        done = run(state, "--check", command)
        assert (done.returncode, done.stdout.strip()) == (0, "allow"), command


def test_check_allows_a_claim_that_a_reviewer_of_the_session_backed(state, tmp_path):
    path = transcript(tmp_path, *foreground_reviewer())
    done = run(state, "--check", CLAIM, "--transcript", path)
    assert (done.returncode, done.stdout.strip()) == (0, "allow")


def test_check_denies_the_claim_when_the_reviewer_said_broken(state, tmp_path):
    path = transcript(tmp_path, *foreground_reviewer(report="VERDICT: BROKEN - nothing runs it"))
    done = run(state, "--check", CLAIM, "--transcript", path)
    assert done.returncode == 1 and "not HOLDS" in done.stdout


def test_the_brief_marker_is_a_sentence_of_the_brief_the_package_prints():
    brief = todo.review_brief(TASK)
    assert review_gate.BRIEF_MARKER in brief
    assert f"Task: {TASK}" in brief  # the line the gate matches on


def test_a_denial_names_the_command_a_user_of_the_package_has():
    assert "tn todo done" in review_gate.PROCEDURE and "s.todo" not in review_gate.PROCEDURE


# ---- hook mode --------------------------------------------------------------------------------------------------------


def test_the_hook_prints_the_deny_json_and_logs_it_under_the_state_dir(state):
    done = run(state, stdin=call(CLAIM))
    assert done.returncode == 0 and done.stderr == ""
    out = json.loads(done.stdout)["hookSpecificOutput"]
    assert (out["hookEventName"], out["permissionDecision"]) == ("PreToolUse", "deny")
    assert "tn review-gate" in out["permissionDecisionReason"]
    assert "deny session=s1" in (state / "todonauta" / "review_gate.log").read_text()


def test_the_hook_says_nothing_to_let_a_call_through(state):
    for payload in (call("ls"), call(PLAIN), call(CLAIM, tool="Read")):  # a tool that runs no shell is not read, whatever its input says
        done = run(state, stdin=payload)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_the_hook_checks_monitor_like_bash(state):
    done = run(state, stdin=call(CLAIM, tool="Monitor"))
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_tool_that_takes_an_argv_list_is_not_read(state):
    payload = json.dumps({"tool_name": "mcp__any__run", "tool_input": {"cmd": ["tn", "todo", "done", "--reviewed", HOLDS, TASK]}})
    done = run(state, stdin=payload)
    assert (done.returncode, done.stdout) == (0, "")


# ---- a tool of the user's own, named in config.toml -------------------------------------------------------------------


def tool_call(tool, **tool_input):
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "transcript_path": None, "session_id": "s1"})


def name_tools(state, text):
    config = state.parent / ".config" / "todonauta" / "config.toml"  # `run` sets HOME to the state dir's parent
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")


def test_a_tool_that_config_toml_names_is_read_from_its_argv_list(state):
    name_tools(state, 'review_tools = ["any_run"]\n')
    done = run(state, stdin=tool_call("any_run", cmd=["tn", "todo", "done", "--reviewed", HOLDS, TASK], timeout=30))
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "cannot read this session's transcript" in done.stdout


def test_a_named_tool_may_hold_the_command_as_a_string_in_command_or_cmd(state):
    name_tools(state, 'review_tools = ["any_run"]\n')
    for field in ("command", "cmd"):
        done = run(state, stdin=tool_call("any_run", **{field: CLAIM}))
        assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", field


def test_a_named_tool_with_other_commands_or_no_command_is_let_through(state):
    name_tools(state, 'review_tools = ["any_run"]\n')
    for payload in (
        tool_call("any_run", cmd=["ls", "-la"]),
        tool_call("any_run", cmd=["tn", "todo", "done", "x: y"]),  # a plain done is left to `tn todo`, which gates it itself
        tool_call("any_run", cmd=None),
        tool_call("any_run", cmd=[1, 2]),
        tool_call("any_run"),
    ):
        done = run(state, stdin=payload)
        assert (done.returncode, done.stdout) == (0, ""), payload


def test_a_tool_that_config_toml_does_not_name_is_still_not_read(state):
    name_tools(state, 'review_tools = ["any_run"]\n')
    done = run(state, stdin=tool_call("another_run", cmd=["tn", "todo", "done", "--reviewed", HOLDS, TASK]))
    assert (done.returncode, done.stdout) == (0, "")


def test_a_config_toml_that_cannot_be_read_costs_only_the_named_tools_and_is_logged(state):
    name_tools(state, "review_tools = 3\n")
    done = run(state, stdin=tool_call("any_run", cmd=["tn", "todo", "done", "--reviewed", HOLDS, TASK]))
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert "review_tools not read" in (state / "todonauta" / "review_gate.log").read_text()
    assert json.loads(run(state, stdin=call(CLAIM)).stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"  # Bash is read all the same


def test_bash_and_monitor_never_read_config_toml(state):
    name_tools(state, "review_tools = 3\n")  # broken: reading it would be logged
    run(state, stdin=call(CLAIM))
    run(state, stdin=call(CLAIM, tool="Monitor"))
    assert "review_tools not read" not in (state / "todonauta" / "review_gate.log").read_text()


def test_the_seam_replaces_config_toml(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))  # no file there: the defaults
    monkeypatch.setattr(review_gate, "REVIEW_TOOLS", ["seam_run"])
    assert review_gate.shell_command({"tool_name": "seam_run", "tool_input": {"cmd": ["a", "b c"]}}) == "a 'b c'"
    assert review_gate.shell_command({"tool_name": "other", "tool_input": {"cmd": ["a"]}}) is None


def test_the_hook_fails_open_on_garbage_and_logs_the_error(state):
    done = run(state, stdin="{not json")
    assert (done.returncode, done.stdout) == (0, "")
    assert "error" in (state / "todonauta" / "review_gate.log").read_text()


def test_review_gate_off_switches_the_hook_off(state):
    env = {**os.environ, "XDG_STATE_HOME": str(state), "REVIEW_GATE": "off"}
    done = subprocess.run(
        [sys.executable, "-m", "todonauta", "review-gate"], input=call(CLAIM), env=env, capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stdout) == (0, "")


# ---- what the package carries -----------------------------------------------------------------------------------------


def test_the_module_names_no_tool_of_the_authors():
    text = Path(review_gate.__file__).read_text(encoding="utf-8")
    for private in ("mcp__", ".claude/logs", "~/bin"):  # an MCP tool's name, the author's log folder, the author's tools folder
        assert private not in text, private
