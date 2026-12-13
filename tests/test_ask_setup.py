"""`tn ask --setup` and `--teardown` (ADR-052): one command writes the hook and the opener into Claude Code's settings.

Every test points CLAUDE_CONFIG_DIR at a temporary folder; nothing touches the real ~/.claude.
"""

import json

import pytest

from todonauta import ask
from todonauta.ask import setup

SPLIT = "my-split --wait"

THEIRS = {
    "env": {"SOME_FLAG": "1"},
    "hooks": {
        "PreToolUse": [
            {"hooks": [{"type": "command", "command": "/opt/agent-hook"}]},
            {"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": "/opt/colour needs_approval"}]},
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/guard"}]},
        ],
        "Stop": [{"hooks": [{"type": "command", "command": "/opt/stop"}]}],
    },
    "model": "opus",
    "statusLine": {"type": "command", "command": "/opt/línea"},
}


class Home:
    def __init__(self, tmp_path):
        self.config = tmp_path / "claude"
        self.config.mkdir()
        self.settings = self.config / "settings.json"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self.tn = bin_dir / "tn"
        self.tn.write_text("#!/bin/sh\n")
        self.tn.chmod(0o755)
        self.env = {"CLAUDE_CONFIG_DIR": str(self.config), "PATH": str(bin_dir)}
        self.said = []

    def write(self, settings, indent=2):
        self.settings.write_text(json.dumps(settings, indent=indent, ensure_ascii=False) + "\n")

    def read(self):
        return json.loads(self.settings.read_text())

    def run(self, teardown=False, dry_run=False, split=SPLIT, keys=None, **env):
        """Run as the tn in `self.tn` (the running command), whatever PATH holds."""
        self.said = []
        return setup.run(teardown, dry_run, {**self.env, **env}, None if teardown else split, keys, self.said.append,
                         own=str(self.tn))

    @property
    def output(self):
        return "\n".join(self.said)

    def ours(self):
        return [entry for entry in self.read().get("hooks", {}).get("PreToolUse", [])
                if any(setup.is_ours(hook) for hook in entry.get("hooks", []))]


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


def test_a_missing_settings_file_is_created_with_the_hook_and_the_opener(home):
    assert home.run() == 0
    settings = home.read()
    assert settings["env"] == {"TN_ASK_SPLIT": SPLIT}
    assert settings["hooks"]["PreToolUse"] == [
        {"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": f"{home.tn} ask --hook", "timeout": 10}]}]
    assert not list(home.config.glob("*.bak")) and "new Claude Code session" in home.output


def test_everything_else_in_the_file_is_left_as_it_was(home):
    home.write(THEIRS)
    home.run(keys=",mtx")
    settings = home.read()
    assert settings["env"] == {"SOME_FLAG": "1", "TN_ASK_SPLIT": SPLIT, "TN_ASK_KEYS": ",mtx"}
    entries = settings["hooks"]["PreToolUse"]
    assert entries[:3] == THEIRS["hooks"]["PreToolUse"]  # their AskUserQuestion entry is not merged into
    assert entries[3]["matcher"] == "AskUserQuestion" and len(entries) == 4
    assert {key: value for key, value in settings.items() if key not in ("env", "hooks")} == {
        "model": "opus", "statusLine": {"type": "command", "command": "/opt/línea"}}
    assert settings["hooks"]["Stop"] == THEIRS["hooks"]["Stop"]
    assert "/opt/línea" in home.settings.read_text()  # not escaped to í


def test_running_it_twice_changes_nothing(home):
    home.write(THEIRS)
    home.run(keys=",mtx")
    first = home.settings.read_text()
    backup = home.settings.with_name("settings.json.tn-ask.bak")
    backup.unlink()
    assert home.run(keys=",mtx") == 0
    assert home.settings.read_text() == first and "nothing to change" in home.output
    assert not backup.exists()  # nothing written, nothing backed up


def test_the_old_file_is_backed_up_before_a_change(home):
    home.write(THEIRS)
    before = home.settings.read_text()
    home.run()
    assert home.settings.with_name("settings.json.tn-ask.bak").read_text() == before
    assert "settings.json.tn-ask.bak" in home.output


def test_teardown_gives_back_the_file_it_found(home):
    home.write(THEIRS)
    before = home.settings.read_text()
    home.run(keys=",mtx")
    assert home.run(teardown=True) == 0
    assert home.settings.read_text() == before
    assert "took out the hook" in home.output and "TN_ASK_SPLIT and TN_ASK_KEYS" in home.output


def test_teardown_takes_out_only_our_hook_from_a_shared_entry(home):
    shared = {"hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [
        {"type": "command", "command": "/opt/colour"}, {"type": "command", "command": "/somewhere/tn ask --hook"}]}]}}
    home.write(shared)
    home.run(teardown=True)
    assert home.read() == {"hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [
        {"type": "command", "command": "/opt/colour"}]}]}}


def test_a_file_that_only_held_our_settings_is_left_empty_not_deleted(home):
    home.run()
    home.run(teardown=True)
    assert home.read() == {}


def test_teardown_with_nothing_to_take_out_writes_nothing(home):
    assert home.run(teardown=True) == 0 and not home.settings.exists()
    home.write(THEIRS)
    before = home.settings.read_text()
    assert home.run(teardown=True) == 0
    assert home.settings.read_text() == before and "nothing to change" in home.output


def test_a_hook_of_ours_with_an_old_path_is_updated_not_added_twice(home):
    home.write({"hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [
        {"type": "command", "command": "/old/place/tn ask --hook", "timeout": 30}]}]}})
    home.run()
    assert len(home.ours()) == 1
    assert home.ours()[0]["hooks"] == [{"type": "command", "command": f"{home.tn} ask --hook", "timeout": 30}]


def test_a_file_that_is_not_json_is_refused_and_left_alone(home):
    home.settings.write_text('{"env": {,}')
    assert home.run() == 2
    assert home.settings.read_text() == '{"env": {,}' and "not valid JSON" in home.output
    assert not list(home.config.glob("*.bak"))


@pytest.mark.parametrize("settings", [[1, 2], {"hooks": []}, {"hooks": {"PreToolUse": {}}}, {"env": "x"}])
def test_a_file_of_an_unexpected_shape_is_refused(home, settings):
    home.write(settings)
    before = home.settings.read_text()
    assert home.run() == 2 and home.settings.read_text() == before


def test_a_dry_run_shows_the_change_and_writes_nothing(home):
    home.write(THEIRS)
    before = home.settings.read_text()
    assert home.run(dry_run=True) == 0
    assert home.settings.read_text() == before and not list(home.config.glob("*.bak"))
    assert '+    "TN_ASK_SPLIT": "my-split --wait"' in home.output and "dry run" in home.output


def test_the_file_s_own_indent_is_kept(home):
    home.write(THEIRS, indent=4)
    home.run()
    assert '\n    "env": {\n        "SOME_FLAG": "1",' in home.settings.read_text()


APPLE = """{
  "env" : {
    "SOME_FLAG" : "1"
  },
  "hooks" : {
    "PreToolUse" : [
      {
        "hooks" : [
          {
            "command" : "\\/opt\\/guard",
            "type" : "command"
          }
        ],
        "matcher" : "Bash"
      }
    ]
  },
  "model" : "opus"
}"""


def test_a_file_in_apple_s_json_layout_only_gains_lines(home):
    home.settings.write_text(APPLE)
    home.run(keys=",mtx")
    text = home.settings.read_text()
    assert '"TN_ASK_SPLIT" : "my-split --wait"' in text and f'"command" : "{home.tn}'.replace("/", "\\/") in text
    plan_lines = [line for line in setup.Plan(home.settings, APPLE, text).diff().splitlines()
                  if line.startswith(("-", "+")) and not line.startswith(("---", "+++"))]
    removed = [line for line in plan_lines if line.startswith("-")]
    assert removed == ['-    "SOME_FLAG" : "1"']  # only to gain a comma
    assert home.run(teardown=True) == 0 and home.settings.read_text() == APPLE
    assert "spacing changes" not in home.output


def test_a_layout_it_cannot_write_back_is_said_before_it_changes(home):
    home.settings.write_text('{"env": {"SOME_FLAG": "1"}}\n')
    home.run()
    assert "spacing changes" in home.output and home.read()["env"]["SOME_FLAG"] == "1"


def test_an_opener_already_in_the_settings_is_kept(home):
    home.write({"env": {"TN_ASK_SPLIT": "theirs"}})
    home.run(split=None)
    assert home.read()["env"]["TN_ASK_SPLIT"] == "theirs" and "kept" in home.output


def test_the_opener_can_come_from_the_shell(home):
    home.run(split=None, TN_ASK_SPLIT="from-shell")
    assert home.read()["env"]["TN_ASK_SPLIT"] == "from-shell"


def test_with_no_opener_the_hook_is_registered_and_what_is_missing_is_said(home):
    assert home.run(split=None) == 0
    assert "env" not in home.read() and len(home.ours()) == 1
    assert "Missing:" in home.output and "--split" in home.output


@pytest.mark.parametrize("terminal", [{"ITERM_SESSION_ID": "w0t1p0:0F3C2E9A-1B2C-4D5E-8F90-123456789ABC"},
                                      {"TMUX": "/tmp/tmux-501/default,1,0"}])
def test_run_from_tmux_or_iterm2_the_built_in_opener_is_written(home, terminal):
    assert home.run(split=None, **terminal) == 0
    assert home.read()["env"]["TN_ASK_SPLIT"] == f"{home.tn} ask --open auto"
    assert "built-in opener" in home.output and "Missing:" not in home.output


def test_an_opener_of_the_user_s_own_wins_over_the_built_in(home):
    home.run(TMUX="/tmp/tmux-501/default,1,0")
    assert home.read()["env"]["TN_ASK_SPLIT"] == SPLIT


def test_empty_keys_take_the_keys_out(home):
    home.write({"env": {"TN_ASK_KEYS": ",mtx", "TN_ASK_SPLIT": SPLIT}})
    home.run(keys="")
    assert home.read()["env"] == {"TN_ASK_SPLIT": SPLIT}


def test_the_hook_and_the_opener_run_this_tn_not_a_foreign_one_first_on_path(home, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "tn").write_text("#!/bin/sh\necho another program\n")
    (foreign / "tn").chmod(0o755)
    home.run(split=None, PATH=f"{foreign}:{home.env['PATH']}", TMUX="/tmp/tmux-501/default,1,0")
    assert home.ours()[0]["hooks"][0]["command"] == f"{home.tn} ask --hook"
    assert home.read()["env"]["TN_ASK_SPLIT"] == f"{home.tn} ask --open auto"


def test_without_tn_on_path_the_hook_still_runs_this_tn(home):
    home.run(PATH="/nowhere")
    assert home.ours()[0]["hooks"][0]["command"] == f"{home.tn} ask --hook"
    assert "Missing:" not in home.output


def test_the_default_place_is_the_home_claude_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert setup.settings_path({}) == tmp_path / ".claude" / "settings.json"


def test_a_linked_settings_file_stays_a_link(home, tmp_path):
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text(json.dumps(THEIRS) + "\n")
    home.settings.symlink_to(real)
    home.run()
    assert home.settings.is_symlink() and "TN_ASK_SPLIT" in real.read_text()


def test_a_file_changed_while_it_ran_is_not_overwritten(home):
    home.write(THEIRS)
    plan = setup.plan_setup(home.env, SPLIT)
    home.write({"model": "sonnet"})
    with pytest.raises(setup.SetupError, match="changed while this ran"):
        setup.write(plan)
    assert home.read() == {"model": "sonnet"}


def test_the_file_keeps_its_permissions(home):
    home.write(THEIRS)
    home.settings.chmod(0o600)
    home.run()
    assert home.settings.stat().st_mode & 0o777 == 0o600
    assert not list(home.config.glob(".settings.json.*.tmp"))


# ---- through `tn ask` -----------------------------------------------------------------------------------------------


def test_tn_ask_setup_through_the_command_line(home, capsys):
    assert ask.main(["--setup", "--split", SPLIT, "--keys", ",mtx"], home.env) == 0
    assert home.read()["env"] == {"TN_ASK_SPLIT": SPLIT, "TN_ASK_KEYS": ",mtx"}
    assert ask.main(["--teardown"], home.env) == 0
    assert home.read() == {}
    assert "tn ask --setup" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["--setup", "questions.json"], ["--teardown", "--split", "x"], ["--split", "x", "q.json"],
                                  ["--dry-run", "q.json"], ["--setup", "--hook"]])
def test_setup_options_out_of_place_are_a_usage_error(argv, home):
    with pytest.raises(SystemExit) as stop:
        ask.main(argv, home.env)
    assert stop.value.code == 2
    assert not home.settings.exists()
