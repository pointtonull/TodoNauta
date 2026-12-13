"""`config.toml`: the projects folder, the personal list and the rules file (ADR-063).

The defaults are proved by the carried suites too (they build their projects under `HOME/Documents/Projects`); this file checks
what the file changes: each reader follows it, the hook names the rules file only when it is set, a broken file is named.
"""

import json
import os
import subprocess
import sys

import pytest

from todonauta import delegate, todo

LIST = "# Current\n\n- [-] a: one\n\n# Backlog\n\n- [ ] b: two\n"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """A home of its own, read by every module: nothing here may read the author's config.toml or lists."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(todo, "HOME", folder)
    return folder


def write_config(home, text):
    path = home / ".config" / "todonauta" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_no_file_gives_the_defaults_under_home(home):
    assert delegate.settings(home) == {
        "projects_dir": home / "Documents" / "Projects",
        "personal_list": home / "Documents" / "Projects" / "Main" / "TODO.md",
        "rules_file": None,
        "new_tab_color": False,
        "sorter": None,
        "local_llm": None,
        "review_tools": [],
    }


def test_the_two_optional_tools_are_paths_that_are_unset_until_the_file_names_them(home, tmp_path):
    write_config(home, f'sorter = "~/bin/my-sorter"\nlocal_llm = "{tmp_path}/llm"\n')
    found = delegate.settings(home)
    assert found["sorter"] == home / "bin" / "my-sorter"
    assert found["local_llm"] == tmp_path / "llm"


def test_review_tools_are_the_names_the_file_gives_and_none_until_it_does(home):
    write_config(home, 'review_tools = ["a_tool", "another"]\n')
    assert delegate.settings(home)["review_tools"] == ["a_tool", "another"]
    write_config(home, "review_tools = []\n")
    assert delegate.settings(home)["review_tools"] == []


def test_new_tab_color_is_a_switch_that_is_off_until_the_file_turns_it_on(home):
    write_config(home, "new_tab_color = true\n")
    assert delegate.settings(home)["new_tab_color"] is True
    write_config(home, "new_tab_color = false\n")
    assert delegate.settings(home)["new_tab_color"] is False


def test_a_tilde_is_the_home_given_and_an_absolute_path_stays(home, tmp_path):
    write_config(home, f'projects_dir = "~/code"\nrules_file = "{tmp_path}/rules.md"\n')
    found = delegate.settings(home)
    assert found["projects_dir"] == home / "code"
    assert found["rules_file"] == tmp_path / "rules.md"
    assert found["personal_list"] == home / "code" / "Main" / "TODO.md"  # the default follows the projects folder


def test_the_personal_list_may_sit_outside_the_projects_folder(home):
    write_config(home, 'personal_list = "~/notes/TODO.md"\n')
    assert delegate.settings(home)["personal_list"] == home / "notes" / "TODO.md"


def test_xdg_config_home_moves_the_file(home, tmp_path, monkeypatch):
    elsewhere = tmp_path / "xdg"
    (elsewhere / "todonauta").mkdir(parents=True)
    (elsewhere / "todonauta" / "config.toml").write_text('projects_dir = "~/work"\n')
    write_config(home, 'projects_dir = "~/ignored"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(elsewhere))
    assert delegate.settings(home)["projects_dir"] == home / "work"


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("projects_dir = ", "Invalid"),
        ('project_dir = "~/x"\n', "unknown setting project_dir"),
        ('projects_dir = "code"\n', "must be an absolute path"),
        ("projects_dir = 3\n", "must be an absolute path"),
        ('new_tab_color = "yes"\n', "new_tab_color must be true or false"),
        ('sorter = "my-sorter"\n', "sorter must be an absolute path"),
        ("local_llm = 3\n", "local_llm must be an absolute path"),
        ('review_tools = "a_tool"\n', "review_tools must be a list of tool names"),
        ("review_tools = [3]\n", "review_tools must be a list of tool names"),
        ('review_tools = [""]\n', "review_tools must be a list of tool names"),
    ],
)
def test_a_broken_file_is_a_value_error_that_names_it(home, text, says):
    path = write_config(home, text)
    with pytest.raises(ValueError, match=says) as error:
        delegate.settings(home)
    assert str(error.value).startswith(f"{path}: ")


def test_the_delegate_module_finds_the_projects_in_the_configured_folder(home):
    write_config(home, 'projects_dir = "~/code"\n')
    assert todo.load_t_delegate().PROJECT_ROOTS == [home / "code"]


def test_the_picker_lists_the_configured_folder(home):
    write_config(home, 'projects_dir = "~/code"\n')
    probe = "from todonauta import picker; print(picker.PROJECTS_DIR)"
    done = subprocess.run([sys.executable, "-c", probe], env=os.environ, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == str(home / "code"), done.stderr


def test_the_picker_reads_the_new_tab_color_switch(home):
    probe = "from todonauta import picker; print(picker.NEW_TAB_COLOR)"

    def run():
        done = subprocess.run([sys.executable, "-c", probe], env=os.environ, capture_output=True, text=True, timeout=60)
        return done.stdout.strip(), done.stderr

    assert run() == ("False", "")
    write_config(home, "new_tab_color = true\n")
    assert run() == ("True", "")


def test_main_list_and_sweep_all_follow_the_file(home):
    write_config(home, 'projects_dir = "~/code"\npersonal_list = "~/notes/TODO.md"\n')
    for path in (home / "code" / "A" / "TODO.md", home / "notes" / "TODO.md", home / "Documents" / "Projects" / "B" / "TODO.md"):
        path.parent.mkdir(parents=True)
        path.write_text(LIST)
    assert todo.main_list() == home / "notes" / "TODO.md"
    assert todo.project_lists() == [home / "code" / "A" / "TODO.md", home / "notes" / "TODO.md"]  # not the default folder's B


def session_start(home, project):
    event = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(project), "source": "startup"}
    env = {**os.environ, "PTODO_STATE_DIR": str(home / "state"), "PTODO_SIMILAR": "off"}
    done = subprocess.run(
        [sys.executable, "-m", "todonauta", "todo", "hook"], cwd=project, env=env, input=json.dumps(event),
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.fixture()
def project(home):
    folder = home / "proj"
    folder.mkdir()
    (folder / "TODO.md").write_text(LIST)
    return folder


def test_the_hook_names_the_rules_file_only_when_one_is_set(home, project):
    assert session_start(home, project).splitlines()[0] == f"Project task list {project / 'TODO.md'}"
    write_config(home, 'rules_file = "~/rules/todo.md"\n')
    first = session_start(home, project).splitlines()[0]
    assert first == f"Project task list {project / 'TODO.md'} (workflow: {home / 'rules' / 'todo.md'})"


def test_a_broken_file_costs_the_hook_only_the_rules_note(home, project):
    write_config(home, 'rules = "~/rules/todo.md"\n')
    context = session_start(home, project)
    assert context.splitlines()[0] == f"Project task list {project / 'TODO.md'}"
    assert "a: one" in context
    assert "unknown setting rules" in (home / "state" / "hook.log").read_text()
