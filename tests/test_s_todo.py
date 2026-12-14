import fcntl
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

# `tn todo`: the module the tests load afresh each time, and the command the few that run it as a process use.
TODO_FILE = importlib.util.find_spec("todonauta.todo").origin
TN_TODO = [sys.executable, "-m", "todonauta", "todo"]

SAMPLE = """\
# Current

- [x] shipped thing
- [ ] write docs
- [ ] fix bug PROJ-12!!: in parser
- [-] refactor loader

# Backlog

- [ ] later one
- [f] abandoned
"""


def _load_module():
    spec = importlib.util.spec_from_file_location("todonauta.todo", TODO_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def pt(tmp_path, monkeypatch):
    module = _load_module()
    home = tmp_path / "home"
    (home / "proj" / "sub").mkdir(parents=True)
    monkeypatch.setattr(module, "HOME", home)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(module, "LOG_PATH", tmp_path / "state" / "hook.log")
    for var in ("PTODO", "PTODO_COLOR", "NO_COLOR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "CLAUDECODE", "PTODO_REVIEW", "XDG_CONFIG_HOME"):  # the developer's own environment must not change the result (a Claude session sets the last two: `start` would bind it, and the /clear handover would find its pid; XDG_CONFIG_HOME would point `tn` at their own config.toml, ADR-063)
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PTODO_SIMILAR", "off")  # `add` would ask the real Haiku (7 s, the open tasks go to Anthropic); the similar-task tests turn it on with a fake
    monkeypatch.setenv("PTODO_ACTION", "off")  # and its action check would too (the new task's text); the tests of that check turn it on with a fake (`fake_action_model`)
    # `add --sorted` runs `sorter --record`: a test that forgets its fake must not write the real verdict cache
    monkeypatch.setattr(module, "SORT_HUMAN", tmp_path / "no-bin" / "sorter")
    # The package names no local model unless config.toml does (ADR-063's amendment of 2026-12-09): the tests of how one is run get a path to run
    monkeypatch.setattr(module, "LOCAL_LLM", Path("/carried/local_llm"))
    module.proj = home / "proj"
    return module


def write_todo(pt, text=SAMPLE):
    path = pt.proj / "TODO.md"
    path.write_text(text, encoding="utf-8")
    return path


def lines_of(text):
    return text.splitlines()


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def plain(text):
    return ANSI_RE.sub("", text)


# ---- parsing and selection


def test_parse_finds_every_task_line(pt):
    tasks = pt.parse(lines_of(SAMPLE))
    assert [(t.section, t.status, t.text) for t in tasks] == [
        ("Current", "x", "shipped thing"),
        ("Current", " ", "write docs"),
        ("Current", " ", "fix bug PROJ-12!!: in parser"),
        ("Current", "-", "refactor loader"),
        ("Backlog", " ", "later one"),
        ("Backlog", "f", "abandoned"),
    ]


def test_select_by_number_text_and_default(pt):
    tasks = pt.parse(lines_of(SAMPLE))
    assert pt.select(tasks, "1").text == "write docs"
    assert pt.select(tasks, "4").text == "later one"
    assert pt.select(tasks, "LOADER").text == "refactor loader"
    assert pt.select(tasks, None).text == "refactor loader"
    for bad, message in (("9", "no open task 9"), ("zzz", "no match"), ("o", "matches")):
        with pytest.raises(pt.TodoError) as err:
            pt.select(tasks, bad)
        assert message.split()[0] in str(err.value) or "no open task" in str(err.value)


def test_select_default_needs_exactly_one_in_progress(pt):
    none = pt.parse(lines_of("# Current\n\n- [ ] a\n"))
    with pytest.raises(pt.TodoError, match="no task is in progress"):
        pt.select(none, None)
    two = pt.parse(lines_of("# Current\n\n- [-] a\n- [-] b\n"))
    with pytest.raises(pt.TodoError, match="several"):
        pt.select(two, None)


def test_render_head_lists_doing_then_next_open(pt):
    head = pt.render_head(pt.parse(lines_of(SAMPLE)), 1)
    assert head.splitlines() == [
        "TODO.md: 1 in progress · 3 open · 1 done",
        "  3. [-] refactor loader",
        "  1. [ ] write docs",
        "  … 2 more open",
    ]


def test_render_head_names_the_project(pt):
    head = pt.render_head(pt.parse(lines_of(SAMPLE)), 1, "Aurelian")
    assert head.splitlines()[0] == "Aurelian: 1 in progress · 3 open · 1 done"


def test_the_head_counts_a_dropped_task_neither_as_open_nor_as_done(pt):
    head = pt.render_head(pt.parse(lines_of(SAMPLE)), 5, "proj")
    assert head.splitlines()[0] == "proj: 1 in progress · 3 open · 1 done"  # [x] is the one done: an [f] no longer makes sense (ADR-022)
    assert "abandoned" not in head


def test_the_hook_head_counts_a_dropped_task_neither_as_open_nor_as_done(pt):
    write_todo(pt, "# Current\n\n- [-] doing\n- [f] gave up one\n\n# Backlog\n\n- [f] gave up two\n")
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))["hookSpecificOutput"]
    assert "1 in progress · 0 open · 0 done" in out["additionalContext"] and "gave up" not in out["additionalContext"]


def test_project_name_is_the_folder_holding_the_todo(pt):
    assert pt.project_name(write_todo(pt)) == "proj"


def test_project_name_uses_the_spelling_on_disk(pt):
    write_todo(pt)
    shouted = pt.proj.parent / "PROJ"
    if not shouted.exists():
        pytest.skip("case-sensitive volume: only one spelling reaches the folder")
    assert pt.project_name(shouted / "TODO.md") == "proj"


def test_render_head_empty(pt):
    assert pt.render_head(pt.parse(lines_of("# Current\n\n"))).endswith("(nothing open)")


# ---- mutation


def test_add_goes_to_backlog_before_done_items(pt):
    lines = lines_of(SAMPLE)
    pt.do_add(lines, "new thing")
    backlog = [line for line in lines[lines.index("# Backlog") :] if line.startswith("- [")]
    assert backlog == ["- [ ] later one", "- [ ] new thing", "- [f] abandoned"]


def test_add_current_and_creates_missing_sections(pt):
    lines = []
    pt.do_add(lines, "first", current=True)
    pt.do_add(lines, "second")
    assert pt.tidy(lines) == ["# Current", "", "- [ ] first", "", "# Backlog", "", "- [ ] second"]


def test_start_moves_to_top_of_current_and_keeps_the_other_in_progress(pt):
    lines = lines_of(SAMPLE)
    task = pt.select(pt.parse(lines), "later one")
    assert pt.do_start(lines, task) == []  # nothing displaced: project lists are shared by several sessions
    current = [line for line in lines[: lines.index("# Backlog")] if line.startswith("- [")]
    assert current[0] == "- [-] later one"
    assert "- [-] refactor loader" in current
    assert "- [ ] later one" not in lines


def test_start_only_puts_the_other_in_progress_tasks_back(pt):
    lines = lines_of(SAMPLE)
    demoted = pt.do_start(lines, pt.select(pt.parse(lines), "docs"), only=True)
    assert demoted == ["refactor loader"]
    assert [t.text for t in pt.parse(lines) if t.status == "-"] == ["write docs"]
    assert "- [ ] refactor loader" in lines


def test_done_sinks_to_the_bottom_of_its_paragraph(pt):
    lines = pt.do_fmt(lines_of(SAMPLE))
    pt.do_finish(lines, pt.select(pt.parse(lines), None), "x")
    current = [line for line in lines[: lines.index("# Backlog")] if line.startswith("- [")]
    assert current == [
        "- [ ] write docs",
        "- [ ] fix bug PROJ-12!!: in parser",
        "- [x] shipped thing",
        "- [x] refactor loader",
    ]


def test_dropped_sinks_to_the_bottom_too(pt):
    lines = pt.do_fmt(lines_of(SAMPLE))
    pt.do_finish(lines, pt.select(pt.parse(lines), "later one"), "f")
    backlog = [line for line in lines[lines.index("# Backlog") :] if line.startswith("- [")]
    assert backlog == ["- [f] abandoned", "- [f] later one"]


def test_done_goes_below_the_done_tasks_and_keeps_the_blank_line(pt):
    text = "# Current\n\n- [ ] a\n- [ ] b\n- [x] old\n\n# Backlog\n\n- [ ] c\n"
    lines = lines_of(text)
    pt.do_finish(lines, pt.select(pt.parse(lines), "a"), "x")
    assert lines == lines_of("# Current\n\n- [ ] b\n- [x] old\n- [x] a\n\n# Backlog\n\n- [ ] c\n")


def test_done_on_the_only_task_of_a_section_leaves_it_in_place(pt):
    lines = lines_of("# Current\n\n- [ ] only\n\n# Backlog\n\n- [ ] c\n")
    pt.do_finish(lines, pt.select(pt.parse(lines), "only"), "x")
    assert lines == lines_of("# Current\n\n- [x] only\n\n# Backlog\n\n- [ ] c\n")


def test_done_goes_to_the_bottom_of_its_own_paragraph(pt):
    # as nvim's ,mtx (move '}-1): up to the next blank line, not the end of the section
    lines = lines_of("# Current\n\n- [ ] a\n- [ ] b\n\n- [ ] c\n- [x] d\n\n# Backlog\n\n- [ ] e\n")
    pt.do_finish(lines, pt.select(pt.parse(lines), "a"), "x")
    assert lines == lines_of("# Current\n\n- [ ] b\n- [x] a\n\n- [ ] c\n- [x] d\n\n# Backlog\n\n- [ ] e\n")


def test_done_stops_at_a_heading_with_no_blank_line_before_it(pt):
    lines = lines_of("# Current\n- [ ] a\n- [ ] b\n# Backlog\n- [ ] c\n")
    pt.do_finish(lines, pt.select(pt.parse(lines), "a"), "x")
    assert lines == lines_of("# Current\n- [ ] b\n- [x] a\n# Backlog\n- [ ] c\n")


def test_done_on_a_task_above_any_heading_moves_it_down_its_paragraph(pt):
    lines = lines_of("- [ ] a\n- [ ] b\n\n# Current\n\n- [ ] c\n")
    pt.do_finish(lines, pt.select(pt.parse(lines), "a"), "x")
    assert lines == lines_of("- [ ] b\n- [x] a\n\n# Current\n\n- [ ] c\n")


def test_done_leaves_a_dated_snapshot_below_the_list_alone(pt):
    text = "# Current\n\n- [ ] a\n- [ ] b\n\n# Tue 24 Nov 2026 23:08:37 GMT\n\n- [x] copy\n"
    lines = lines_of(text)
    pt.do_finish(lines, pt.select(pt.parse(lines), "a"), "x")
    assert lines == lines_of("# Current\n\n- [ ] b\n- [x] a\n\n# Tue 24 Nov 2026 23:08:37 GMT\n\n- [x] copy\n")


def test_fmt_orders_each_section(pt):
    out = pt.do_fmt(lines_of(SAMPLE))
    assert out[2:5] == ["- [-] refactor loader", "- [ ] write docs", "- [ ] fix bug PROJ-12!!: in parser"]
    assert out.index("- [x] shipped thing") > out.index("- [ ] fix bug PROJ-12!!: in parser")


def test_tidy_normalises_blank_lines(pt):
    assert pt.tidy(["", "# A", "- [ ] x", "", "", "# B", "", "", "- [ ] y", ""]) == [
        "# A", "", "- [ ] x", "", "# B", "", "- [ ] y",
    ]  # fmt: skip


# ---- titles


def test_title_text_cleans_ticket_bangs_links_and_length(pt):
    assert pt.title_text("PROJ-488!!: fix [the docs](http://x/y) tasks") == "PROJ-488: fix the docs tasks"
    assert len(pt.title_text("x" * 200)) == pt.TITLE_MAX


def test_wanted_title_never_overrides_a_user_name(pt):
    tasks = pt.parse(lines_of(SAMPLE))
    assert pt.wanted_title(tasks, None) == "▸ refactor loader"
    assert pt.wanted_title(tasks, "my own name") is None
    assert pt.wanted_title(tasks, "▸ an older task") is None  # its task is done: not the one that happens to be [-] now
    assert pt.wanted_title(tasks, "▸ refactor loader") is None
    assert pt.wanted_title(pt.parse(lines_of("# Current\n\n- [ ] a\n")), None) is None


FOUR_DOING = """\
# Current

- [-] first task
- [-] second task
- [-] third task: with a colon
- [-] fourth task
- [ ] waiting

# Backlog

- [ ] later one
"""
START_PROMPT = "Work on this task from TODO.md. It is already started ([-]), so don't start it again:\n\n- [-] {}\n  - [ ] a subtask\n"


def test_wanted_title_with_several_in_progress_keeps_the_title_of_the_session_s_own_task(pt):
    tasks = pt.parse(lines_of(FOUR_DOING))
    for own in ("first task", "second task", "third task: with a colon", "fourth task"):
        assert pt.wanted_title(tasks, "▸ " + own) is None  # never renamed to the first [-] task
    assert pt.wanted_title(tasks, None) is None  # no title and no clue: no guess
    assert pt.wanted_title(tasks, "my own name", hint="second task") is None  # a user title wins over a hint


def test_wanted_title_follows_the_hint_among_several_in_progress(pt):
    tasks = pt.parse(lines_of(FOUR_DOING))
    assert pt.wanted_title(tasks, None, hint="third task: with a colon") == "▸ third task: with a colon"
    assert pt.wanted_title(tasks, "▸ first task", hint="fourth task") == "▸ fourth task"
    assert pt.wanted_title(tasks, "▸ fourth task", hint="fourth task") is None  # already titled so
    assert pt.wanted_title(tasks, None, hint="waiting") is None  # a hint at a task that is not [-] is ignored
    assert pt.wanted_title(tasks, "▸ second task", hint="waiting") is None


def test_wanted_title_leaves_a_finished_task_s_title_when_others_are_in_progress(pt):
    text = FOUR_DOING.replace("- [-] first task", "- [x] first task")
    assert pt.wanted_title(pt.parse(lines_of(text)), "▸ first task") is None  # not the second task's title
    assert pt.wanted_title(pt.parse(lines_of(text)), "▸ first task", hint="first task") is None  # a stale binding


def test_prompt_task_reads_only_the_prompt_mta_types(pt):
    assert pt.prompt_task(START_PROMPT.format("second task")) == "second task"
    assert pt.prompt_task("also look at\n- [-] second task\n") is None  # a pasted line later on binds nothing
    assert pt.prompt_task("Work on this task from TODO.md. It is already started.") is None
    assert pt.prompt_task(None) is None


def test_the_hook_names_each_session_after_its_own_task_among_several_in_progress(pt):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    # two sessions started on tasks 2 and 3: no title at SessionStart (it cannot know), the first prompt names them
    for sid, own in (("s2", "second task"), ("s3", "third task: with a colon")):
        start = pt.handle_hook(event("SessionStart", cwd=cwd, source="startup", session_id=sid))["hookSpecificOutput"]
        assert "sessionTitle" not in start
        first = pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_id=sid, prompt=START_PROMPT.format(own)))
        assert first["hookSpecificOutput"]["sessionTitle"] == "▸ " + own
    # later prompts keep the title, even when the list changes and even when the prompt names another task
    for sid, own in (("s2", "second task"), ("s3", "third task: with a colon")):
        later = pt.handle_hook(
            event("UserPromptSubmit", cwd=cwd, session_id=sid, session_title="▸ " + own, prompt="- [-] fourth task")
        )
        assert later is None or "sessionTitle" not in later["hookSpecificOutput"]
    (pt.proj / "TODO.md").write_text(FOUR_DOING.replace("- [-] first task", "- [x] first task"))
    again = pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_id="s2", session_title="▸ second task", prompt="go on"))
    assert "sessionTitle" not in again["hookSpecificOutput"]  # the first task finishing is none of its business


def test_the_hook_keeps_the_title_when_the_payload_omits_session_title(pt):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, prompt=START_PROMPT.format("second task")))
    assert pt.read_binding("s1") == "second task"
    out = pt.handle_hook(event("UserPromptSubmit", cwd=cwd, prompt="go on"))  # the binding stands in for the title
    assert out["hookSpecificOutput"]["sessionTitle"] == "▸ second task"  # set again: the hook cannot see the title


def test_a_session_with_one_task_in_progress_is_still_named_at_start(pt):
    write_todo(pt)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))["hookSpecificOutput"]
    assert out["sessionTitle"] == "▸ refactor loader"
    assert pt.read_binding("s1") == "refactor loader"


def test_a_user_title_binds_nothing(pt):
    write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume", session_title="auth work"))
    assert pt.read_binding("s1") == ""


# ---- a session no task names is titled from its first prompt


def prompted(pt, prompt, **extra):
    """The sessionTitle the hook returns for a prompt (None when it returns none)."""
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt=prompt, **extra))
    return (out or {}).get("hookSpecificOutput", {}).get("sessionTitle")


def test_a_plain_session_with_several_tasks_in_progress_is_titled_from_its_first_prompt(pt):
    write_todo(pt, FOUR_DOING)
    assert prompted(pt, "fix the login bug\nit fails on Safari") == "▸ fix the login bug"
    assert pt.read_binding("s1") == ""  # a prompt is not a task: nothing is bound
    assert prompted(pt, "something else entirely", session_title="▸ fix the login bug") is None  # the title is set: left alone


def test_the_prompt_title_is_clipped_like_a_task_title(pt):
    write_todo(pt, FOUR_DOING)
    title = prompted(pt, "word " * 40)
    assert title.startswith("▸ word word") and title.endswith("…") and len(title) <= len(pt.TITLE_MARK) + pt.TITLE_MAX


def test_later_prompts_keep_the_prompt_title_when_the_payload_omits_session_title(pt):
    write_todo(pt, FOUR_DOING)
    assert prompted(pt, "fix the login bug") == "▸ fix the login bug"
    assert prompted(pt, "now the signup form") == "▸ fix the login bug"  # given again, never moved to the latest prompt


def test_a_slash_command_or_an_empty_prompt_names_nothing_the_next_prompt_does(pt):
    write_todo(pt, FOUR_DOING)
    for prompt in ("/clear", "/model opus", "", "\n  \n", None):
        assert prompted(pt, prompt) is None
    assert prompted(pt, "/home/jane/notes.md is wrong") == "▸ /home/jane/notes.md is wrong"  # a path is not a command
    assert prompted(pt, "later prompt") == "▸ /home/jane/notes.md is wrong"


def test_a_user_title_is_not_replaced_by_the_prompt(pt):
    write_todo(pt, FOUR_DOING)
    assert prompted(pt, "fix the login bug", session_title="auth work") is None


def test_a_task_started_in_a_prompt_titled_session_takes_over_the_title(pt):
    write_todo(pt, FOUR_DOING)
    assert prompted(pt, "fix the login bug") == "▸ fix the login bug"
    pt.write_binding("s1", "second task", own=True)  # what `s.todo start` does inside the session
    assert prompted(pt, "go on", session_title="▸ fix the login bug") == "▸ second task"


def test_a_session_whose_task_finished_is_not_retitled_from_a_later_prompt(pt):
    write_todo(pt, FOUR_DOING)
    pt.write_binding("s1", "second task", own=True)
    assert prompted(pt, "go on") == "▸ second task"
    write_todo(pt, FOUR_DOING.replace("- [-] second task", "- [x] second task"))
    assert prompted(pt, "next thing") is None  # the finished task's title stays; the prompt does not rename it


def test_a_mta_session_on_a_task_no_longer_in_progress_is_titled_from_its_task_line(pt):
    write_todo(pt, FOUR_DOING.replace("- [-] second task", "- [x] second task"))
    assert prompted(pt, START_PROMPT.format("second task")) == "▸ second task"


def test_a_single_task_in_progress_still_names_a_plain_session(pt):
    write_todo(pt)
    assert prompted(pt, "fix the login bug") == "▸ refactor loader"  # the old single-task rule comes before the prompt


def test_start_in_a_claude_session_binds_it(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    pt.handle_hook(event("SessionStart", cwd=cwd, source="startup"))
    code, out, _ = run(pt, monkeypatch, capsys, "start", "waiting")
    assert code == 0 and "started: waiting" in out
    assert pt.read_binding("s1") == "waiting"
    named = pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_title="▸ second task"))
    assert named["hookSpecificOutput"]["sessionTitle"] == "▸ waiting"
    code, title, _ = run(pt, monkeypatch, capsys, "title")  # the CLI says the same for this session
    assert title.strip() == "▸ waiting"


def test_start_outside_a_claude_session_binds_nothing(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    run(pt, monkeypatch, capsys, "start", "waiting")
    sessions = pt.STATE_DIR / "sessions"
    assert not sessions.exists() or not list(sessions.glob("*.task"))


def test_the_state_prune_covers_the_bindings(pt):
    pt.write_binding("old", "x")
    pt.write_binding("new", "y")
    old = pt.task_file("old")
    stale = time.time() - (pt.STATE_TTL_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    pt.prune_state()
    assert not old.exists() and pt.read_binding("new") == "y"


# ---- hook


def event(name, **extra):
    return {"hook_event_name": name, "session_id": "s1", "cwd": "", **extra}


def test_session_start_injects_head_and_names_the_session(pt):
    write_todo(pt)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj / "sub"), source="startup"))["hookSpecificOutput"]
    assert out["sessionTitle"] == "▸ refactor loader"
    assert "proj: 1 in progress" in out["additionalContext"]  # started in a subdirectory
    assert "watchPaths" not in out  # no FileChanged hook to feed (ADR-057)


@pytest.mark.parametrize("source", ["clear", "compact"])
def test_session_start_after_clear_or_compaction_keeps_the_title(pt, source):
    write_todo(pt)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source=source))["hookSpecificOutput"]
    assert "sessionTitle" not in out
    assert "proj: 1 in progress" in out["additionalContext"]


@pytest.mark.parametrize("source", ["startup", "resume", "fork", "clear", "compact"])
def test_session_start_gives_the_head_to_claude_only(pt, source):
    write_todo(pt)
    answer = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source=source))
    assert "systemMessage" not in answer  # the user is shown nothing (TodoNauta ADR-057)
    assert "proj: 1 in progress" in answer["hookSpecificOutput"]["additionalContext"]


def test_session_start_respects_a_user_title_and_agents_and_off(pt, monkeypatch):
    write_todo(pt)
    ev = event("SessionStart", cwd=str(pt.proj), source="resume", session_title="auth work")
    assert "sessionTitle" not in pt.handle_hook(ev)["hookSpecificOutput"]
    assert pt.handle_hook({**ev, "agent_id": "a1"}) is None
    monkeypatch.setenv("PTODO", "off")
    assert pt.handle_hook(ev) is None


def test_no_todo_means_silence(pt):
    assert pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup")) is None
    assert pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj))) is None
    assert pt.handle_hook(event("Stop", cwd=str(pt.proj))) is None


def test_home_is_never_a_project(pt):
    (pt.HOME / "TODO.md").write_text("# Current\n\n- [-] stray\n")
    assert pt.find_todo(pt.proj) is None


# ---- a linked git worktree has its own copy of the tracked TODO.md: the list is the main checkout's (ADR-034)


def git(cwd, *argv, **env):
    """Run git in `cwd` with no user config (a global hook path or signing key must not reach the test)."""
    plain = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *argv], cwd=cwd, env={**os.environ, **plain, **env}, check=True, capture_output=True)


@pytest.fixture()
def repo(pt):
    """`home/repo` with a tracked TODO.md (also at `sub/TODO.md`) and a linked worktree `home/wt` of it."""
    main, wt = pt.HOME / "repo", pt.HOME / "wt"
    (main / "sub").mkdir(parents=True)
    git(main, "init", "-q")
    for folder in (main, main / "sub"):
        (folder / "TODO.md").write_text("# Current\n\n- [ ] alpha\n- [ ] beta\n", encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "list")
    git(main, "worktree", "add", "-q", str(wt), "-b", "side")
    return main, wt


def test_find_todo_from_a_linked_worktree_is_the_main_checkouts_list_at_the_same_place(pt, repo):
    main, wt = repo
    assert pt.find_todo(wt) == (main / "TODO.md").resolve()
    assert pt.find_todo(wt / "sub") == (main / "sub" / "TODO.md").resolve()  # a list below the top, a monorepo's
    assert pt.find_todo(main) == (main / "TODO.md").resolve()  # the main checkout is its own list


def test_start_and_done_from_a_worktree_change_the_main_list_and_leave_the_copy_alone(pt, monkeypatch, capsys, repo):
    main, wt = repo
    assert run(pt, monkeypatch, capsys, "start", "alpha", cwd=wt)[0] == 0
    assert "- [-] alpha" in (main / "TODO.md").read_text()
    assert (wt / "TODO.md").read_text() == "# Current\n\n- [ ] alpha\n- [ ] beta\n"
    assert run(pt, monkeypatch, capsys, "add", "gamma: found on the way", cwd=wt / "sub")[0] == 0
    assert "gamma: found on the way" in (main / "sub" / "TODO.md").read_text()
    assert not list(wt.rglob("*.tmp")) and (wt / "TODO.md").read_text() == "# Current\n\n- [ ] alpha\n- [ ] beta\n"


def test_a_worktree_whose_main_checkout_has_no_such_list_keeps_its_own(pt, repo):
    main, wt = repo
    (wt / "sub" / "deeper").mkdir()
    (wt / "sub" / "deeper" / "TODO.md").write_text("# Current\n\n- [ ] only here\n")  # not in the main checkout
    assert pt.find_todo(wt / "sub" / "deeper") == (wt / "sub" / "deeper" / "TODO.md").resolve()


def test_a_worktree_whose_git_file_names_a_relative_gitdir_is_found_too(pt, repo):
    main, wt = repo
    gitdir = next((main / ".git" / "worktrees").iterdir())
    (wt / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, wt)}\n")  # `worktree.useRelativePaths`
    assert pt.find_todo(wt) == (main / "TODO.md").resolve()


def test_a_submodule_or_a_broken_git_file_is_no_worktree(pt):
    sub = pt.HOME / "sm"
    sub.mkdir()
    (sub / "TODO.md").write_text("# Current\n\n- [ ] mine\n")
    assert pt.find_todo(sub) == (sub / "TODO.md").resolve()  # no .git at all
    (pt.HOME / "modules" / "sm").mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {pt.HOME / 'modules' / 'sm'}\n")  # a submodule: no `commondir` there
    assert pt.find_todo(sub) == (sub / "TODO.md").resolve()
    (sub / ".git").write_text("not a git file")
    assert pt.find_todo(sub) == (sub / "TODO.md").resolve()
    (sub / ".git").write_bytes(b"\xff\xfe")
    assert pt.find_todo(sub) == (sub / "TODO.md").resolve()


def test_user_prompt_injects_only_when_the_head_changed(pt):
    path = write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    first = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ refactor loader"))
    assert first is None  # nothing changed since SessionStart, title already set
    path.write_text(SAMPLE.replace("- [-] refactor loader", "- [x] refactor loader\n- [-] write docs"))
    pt.write_binding("s1", "write docs")  # what `s.todo start "write docs"` does inside the session
    second = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ refactor loader"))
    out = second["hookSpecificOutput"]
    assert "TODO.md changed" in out["additionalContext"]
    assert out["sessionTitle"] == "▸ write docs"


def test_file_changed_says_nothing_when_a_task_is_finished(pt):
    path = write_todo(pt)  # a FileChanged registration left in settings.json stays silent (ADR-057)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    fc = event("FileChanged", file_path=str(path), event="change")
    path.write_text(SAMPLE.replace("- [-] refactor loader", "- [x] refactor loader").replace("- [ ] write docs", "- [f] write docs"))
    assert pt.handle_hook(fc) is None
    assert pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj)))["hookSpecificOutput"]["additionalContext"].startswith("TODO.md changed")


# ---- colour


def test_render_head_is_plain_unless_asked_for_colour(pt):
    tasks = pt.parse(lines_of(SAMPLE))
    assert "\x1b" not in pt.render_head(tasks, 1)
    coloured = pt.render_head(tasks, 1, "proj", color=True)
    assert "\x1b[" in coloured
    assert plain(coloured) == pt.render_head(tasks, 1, "proj")  # same words, same layout


def test_render_head_colours_each_part_with_a_closed_span(pt):
    head = pt.render_head(pt.parse(lines_of(SAMPLE)), 1, "proj", color=True)
    first, doing, nxt, more = head.splitlines()
    assert "\x1b[1mproj\x1b[0m" in first  # project name: bold
    assert "\x1b[33m1 in progress\x1b[0m" in first and "\x1b[32m1 done\x1b[0m" in first
    assert "\x1b[1;33m3. [-]\x1b[0m \x1b[1mrefactor loader\x1b[0m" in doing  # the task in progress stands out
    assert nxt == "  \x1b[2m1. [ ]\x1b[0m write docs"  # the others recede
    assert more == "  \x1b[2m… 2 more open\x1b[0m"
    for line in head.splitlines():  # nothing leaks into the rest of the TUI
        assert line.count("\x1b[0m") == len(re.findall(r"\x1b\[(?!0m)[0-9;]+m", line))


def test_render_head_fades_a_zero_count_and_an_empty_list(pt):
    head = pt.render_head(pt.parse(lines_of("# Current\n\n")), color=True)
    assert "\x1b[2m0 in progress\x1b[0m" in head and "\x1b[2m(nothing open)\x1b[0m" in head
    assert "\x1b[33m" not in head


def test_colour_is_added_after_clipping_so_the_limit_counts_visible_characters(pt):
    long_text = "x" * 200
    head = pt.render_head(pt.parse(lines_of(f"# Current\n\n- [-] {long_text}\n")), color=True)
    task_line = head.splitlines()[1]
    assert plain(task_line) == "  1. [-] " + "x" * 109 + "…"
    assert task_line.endswith("…\x1b[0m")  # the span is closed, not cut in half


def test_session_start_gives_claude_plain_text(pt):
    write_todo(pt)
    answer = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    assert "\x1b" not in answer["hookSpecificOutput"]["additionalContext"]
    assert "\x1b" not in answer["hookSpecificOutput"].get("sessionTitle", "")


def test_user_prompt_context_stays_plain_and_stable(pt):
    path = write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    path.write_text(SAMPLE.replace("- [-] refactor loader", "- [x] refactor loader\n- [-] write docs"))
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ refactor loader"))
    assert "\x1b" not in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(("var", "value"), [("NO_COLOR", "1"), ("PTODO_COLOR", "off"), ("PTODO_COLOR", "OFF")])
def test_the_off_switches_turn_colour_off(pt, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    assert not pt.use_color()


def test_an_empty_no_color_does_not_switch_colour_off(pt, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "")  # the NO_COLOR convention: only a non-empty value counts
    assert pt.use_color()


def as_terminal(monkeypatch, claude_session=False):
    """Make the CLI believe stdout is a terminal, inside a Claude session or not."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    if claude_session:
        monkeypatch.setenv("CLAUDECODE", "1")
    else:
        monkeypatch.delenv("CLAUDECODE", raising=False)


LISTS = (("head",), ("list",), ("list", "--all"), ("up-next",))


def test_the_cli_is_plain_when_stdout_is_not_a_terminal(pt, monkeypatch, capsys):
    write_todo(pt)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    for argv in LISTS:  # capsys is not a tty: this is a pipe, or Claude's own shell
        code, out, _err = run(pt, monkeypatch, capsys, *argv)
        assert code == 0 and out and "\x1b" not in out


@pytest.mark.parametrize("argv", LISTS)
def test_the_cli_colours_its_lists_on_a_terminal_without_changing_the_words(pt, monkeypatch, capsys, argv):
    write_todo(pt)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    _, piped, _ = run(pt, monkeypatch, capsys, *argv)
    as_terminal(monkeypatch)
    code, out, _err = run(pt, monkeypatch, capsys, *argv)
    assert code == 0 and "\x1b[" in out
    assert plain(out) == piped


def test_the_cli_stays_plain_inside_a_claude_session_even_on_a_tty(pt, monkeypatch, capsys):
    write_todo(pt)
    as_terminal(monkeypatch, claude_session=True)
    for argv in LISTS:
        assert "\x1b" not in run(pt, monkeypatch, capsys, *argv)[1]


@pytest.mark.parametrize(("var", "value"), [("NO_COLOR", "1"), ("PTODO_COLOR", "off")])
def test_the_off_switches_also_silence_the_cli(pt, monkeypatch, capsys, var, value):
    write_todo(pt)
    as_terminal(monkeypatch)
    monkeypatch.setenv(var, value)
    for argv in LISTS:
        assert "\x1b" not in run(pt, monkeypatch, capsys, *argv)[1]


def test_cli_list_all_styles_each_status(pt, monkeypatch, capsys):
    write_todo(pt)
    as_terminal(monkeypatch)
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "\x1b[1;33m  3. [-]\x1b[0m \x1b[1mrefactor loader\x1b[0m" in out  # in progress: bold yellow
    assert "\x1b[2m  1. [ ]\x1b[0m write docs" in out  # open: only the number recedes
    assert "\x1b[32m   - [x]\x1b[0m \x1b[2mshipped thing\x1b[0m\n" in out  # done: green, text faded, no empty span after it
    assert "\x1b[31m   - [f]\x1b[0m \x1b[2mabandoned\x1b[0m\x1b[2m  (Backlog)\x1b[0m" in out  # dropped: red, section dim


def test_cli_up_next_says_nothing_open_in_dim(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n")
    as_terminal(monkeypatch)
    assert run(pt, monkeypatch, capsys, "up-next")[1] == "\x1b[2m(nothing open)\x1b[0m\n"


def test_cli_start_colours_the_head_but_not_its_status_line(pt, monkeypatch, capsys):
    write_todo(pt)
    as_terminal(monkeypatch)
    out = run(pt, monkeypatch, capsys, "start", "write docs")[1]
    status, head = out.split("\x1b[1mproj\x1b[0m", 1)  # the head starts at the bold project name
    assert status.splitlines()[0] == "started: write docs"
    assert "\x1b" not in status  # the status line and the hint (ADR-025) are plain text
    assert "\x1b[1;33m1. [-]\x1b[0m" in head and "\x1b[33m2 in progress\x1b[0m" in head


def test_state_older_than_the_ttl_is_pruned(pt):
    write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    old = pt.state_file("old")
    old.write_text("{}")
    long_ago = old.stat().st_mtime - 40 * 86400
    os.utime(old, (long_ago, long_ago))
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    assert not old.exists() and pt.state_file("s1").exists()


def test_hook_command_never_fails_and_logs(pt, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("not json"))
    assert pt.cmd_hook(None) == 0
    assert capsys.readouterr().out == ""
    assert "Traceback" in pt.LOG_PATH.read_text()


# ---- CLI


def run(pt, monkeypatch, capsys, *argv, cwd=None):
    monkeypatch.chdir(cwd or pt.proj)
    code = pt.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_init_start_done_roundtrip(pt, monkeypatch, capsys):
    monkeypatch.setattr(pt.subprocess, "run", lambda *_a, **_k: type("R", (), {"returncode": 1, "stdout": ""})())
    code, *_ = run(pt, monkeypatch, capsys, "init")
    assert code == 0 and (pt.proj / "TODO.md").read_text() == pt.TEMPLATE
    assert run(pt, monkeypatch, capsys, "init")[0] == 1  # refuses to overwrite
    run(pt, monkeypatch, capsys, "add", "--current", "alpha")
    run(pt, monkeypatch, capsys, "add", "beta")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "beta")
    assert code == 0 and "started: beta" in out
    code, out, _ = run(pt, monkeypatch, capsys, "done")
    assert "done: beta" in out
    # `start` promoted beta from Backlog into Current, so that is where it finishes
    assert (pt.proj / "TODO.md").read_text() == "# Current\n\n- [ ] alpha\n- [x] beta\n\n# Backlog\n"


def test_cli_start_promotes_from_backlog_and_leaves_the_other_task_alone(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "later one")
    assert code == 0 and "started: later one" in out and "back to" not in out
    assert "- [-] refactor loader" in path.read_text()


def test_cli_start_only_switches_and_reports_the_displaced_task(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "--only", "later one")
    assert code == 0 and "back to [ ]: refactor loader" in out and "started: later one" in out
    assert "- [ ] refactor loader" in path.read_text()


def test_cli_start_also_is_accepted_and_changes_nothing(pt, monkeypatch, capsys):
    """Callers written when --also was opt-in (the rules file, ,mta in older nvim sessions) keep working."""
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "--also", "later one")
    assert code == 0 and "back to" not in out and "- [-] refactor loader" in path.read_text()


# ---- an exploratory task, its text ending in a lone `+`, is explored into new tasks, not done (TodoNauta ADR-017)


@pytest.mark.parametrize(
    "text, marked",
    [
        ("Learn: SQL window functions +", True),
        ("organize: +", True),
        ("+", True),
        ("area: headline  +", True),  # spaces before the mark, as many as the author typed
        ("notes: note taking with Gen3+", False),  # a + glued to a word is part of the word
        ("Learn: C++", False),
        ("a ++", False),
        ("+ plus first", False),  # only the end counts
        ("Learn: SQL +: window functions", False),
        ("Learn: SQL", False),
    ],
)
def test_exploratory_means_the_text_ends_in_a_lone_plus(pt, text, marked):
    assert pt.exploratory(text) is marked
    task = pt.parse(lines_of(f"# Current\n\n- [ ] {text}  \n"))[0]  # a task's text is already stripped of trailing blanks
    assert pt.exploratory(task.text) is marked


EXPLORE = "# Current\n\n- [-] Learn: SQL window functions +\n- [-] fix the parser\n- [ ] later one\n"


def test_cli_start_on_an_exploratory_task_says_to_explore_and_add_tasks(pt, monkeypatch, capsys):
    write_todo(pt, EXPLORE.replace("- [-] Learn", "- [ ] Learn"))
    code, out, _ = run(pt, monkeypatch, capsys, "start", "window functions")
    assert code == 0 and "started: Learn: SQL window functions +" in out
    assert "Exploratory task" in out and "Do not do the work itself" in out and "tn todo add" in out and "tn todo done" in out
    assert out.index("started:") < out.index("Exploratory task") < out.index("Ready?") < out.index("1. ")  # ADR-025's hint after ADR-017's


def test_cli_start_on_an_ordinary_task_adds_no_hint(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "later one")
    assert code == 0 and "Exploratory" not in out and "Do not do the work" not in out


# ---- starting a task asks whether it is ready to work on (TodoNauta ADR-025)


def test_cli_start_asks_whether_the_task_is_ready_between_the_status_line_and_the_head(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "later one")
    assert code == 0 and "started: later one" in out
    assert "Ready? One idea, small enough for one session, and clear." in out
    assert "split it" in out and "explore the area" in out and "or ask" in out and "tn todo add --sorted" in out
    assert out.index("started:") < out.index("Ready?") < out.index("1. ")


def test_the_ready_hint_is_printed_not_written_to_the_list(pt, monkeypatch, capsys):
    path = write_todo(pt)
    run(pt, monkeypatch, capsys, "start", "later one")
    assert "Ready?" not in path.read_text() and path.read_text().count("\n") == SAMPLE.count("\n")  # a list holds no prose


@pytest.mark.parametrize("argv", [("done", "refactor loader"), ("drop", "later one"), ("moved", "later one", "--to", "Main"), ("head",)])
def test_cli_other_verbs_do_not_ask_whether_the_task_is_ready(pt, monkeypatch, capsys, argv):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, *argv)
    assert code == 0 and "Ready?" not in out


# ---- finishing a task tells the session to comb the rest of the list (TodoNauta ADR-020)


def test_cli_done_says_to_comb_the_list_between_the_status_line_and_the_head(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert code == 0 and "done: refactor loader" in out
    assert "Comb the list" in out and "tn todo done" in out and "tn todo moved" in out
    assert out.index("done:") < out.index("Comb the list") < out.index("1. ")  # between the status line and the head


def test_the_comb_hint_lets_a_clearly_obsolete_task_be_dropped_but_keeps_other_sessions_tasks_and_doubt(pt):
    hint = pt.comb_hint()
    assert 'clearly obsolete' in hint and '`tn todo drop "<text>"`' in hint and "say why in the reply" in hint  # ADR-020, amended
    assert "only the user" not in hint  # the exception to the user-only drop is in the hint, not just the rules file
    assert "Another session's [-] and any [b] task stay as they are" in hint and "In doubt, ask" in hint


def test_the_drop_help_no_longer_says_claude_never_runs_it(pt, capsys):
    with pytest.raises(SystemExit):
        pt.main(["--help"])
    out = capsys.readouterr().out
    assert "Claude never runs it" not in out and "ADR" not in out  # the help screens quote no ADR: a user of the package has no decision log


@pytest.mark.parametrize("argv", [("drop", "later one"), ("moved", "later one", "--to", "Main"), ("start", "later one")])
def test_cli_other_status_commands_do_not_say_to_comb(pt, monkeypatch, capsys, argv):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, *argv)
    assert code == 0 and "Comb the list" not in out


def test_the_comb_hint_is_printed_not_written_to_the_list(pt, monkeypatch, capsys):
    path = write_todo(pt)
    run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert "Comb" not in path.read_text() and path.read_text().count("\n") == SAMPLE.count("\n")  # a list holds no prose


def test_the_first_prompt_on_an_exploratory_task_carries_the_hint_with_the_head(pt):
    write_todo(pt, EXPLORE)
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt=START_PROMPT.format("Learn: SQL window functions +")))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "TODO.md changed" in context  # the head the hook already injects is still there
    assert "Exploratory task, its text ends in +: Learn: SQL window functions +" in context
    assert context.count("Exploratory task") == 1
    again = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt="go on"))
    assert "additionalContext" not in (again or {}).get("hookSpecificOutput", {})  # said once: no hint, no unchanged head, next time


def test_the_hint_comes_alone_when_the_head_is_already_known(pt):
    write_todo(pt, EXPLORE)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))  # the head is in the session's context
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt=START_PROMPT.format("Learn: SQL window functions +")))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("Exploratory task") and "TODO.md changed" not in context


def test_a_visual_mta_prompt_gets_one_hint_per_exploratory_task_only(pt):
    write_todo(pt, EXPLORE + "- [-] other idea +\n")
    prompt = START_PROMPT.format("fix the parser") + "- [-] Learn: SQL window functions +\n- [-] other idea +\n"
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt=prompt))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.count("Exploratory task") == 2
    assert "fix the parser" not in context.split("Exploratory task", 1)[1]  # the ordinary task is not announced


def test_a_prompt_that_is_not_mta_s_gets_no_hint_even_if_it_pastes_a_plus_task(pt):
    write_todo(pt, EXPLORE)
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt="- [-] Learn: SQL window functions +"))
    assert "Exploratory" not in ((out or {}).get("hookSpecificOutput", {}).get("additionalContext") or "")


def test_add_keeps_a_trailing_plus_so_an_exploratory_task_can_be_written(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, *_ = run(pt, monkeypatch, capsys, "add", "Learn: SQL window functions +")
    assert code == 0 and "- [ ] Learn: SQL window functions +\n" in path.read_text()


def test_cli_errors_are_one_line_and_exit_1(pt, monkeypatch, capsys):
    code, out, err = run(pt, monkeypatch, capsys, "head")
    assert code == 1 and err.startswith("tn todo: no TODO.md")
    write_todo(pt)
    code, _, err = run(pt, monkeypatch, capsys, "done", "nothing-like-this")
    assert code == 1 and "no open task matches" in err


def test_cli_list_all_marks_finished_tasks(pt, monkeypatch, capsys):
    write_todo(pt)
    _, out, _ = run(pt, monkeypatch, capsys, "list", "--all")
    assert "   - [x] shipped thing" in out
    assert "  4. [ ] later one  (Backlog)" in out


@pytest.fixture()
def split(monkeypatch):
    """`tn ask`'s built-in opener, stubbed: a test of `edit` never opens a real split in the developer's terminal (they run in one).
    `.here` is what `usable` says, `.opened` what `open_split` was asked, `.status` what it answers."""
    from todonauta.ask import openers

    from types import SimpleNamespace

    seen = SimpleNamespace(here=True, status=0, opened=[])
    monkeypatch.setattr(openers, "usable", lambda opener, *a, **k: seen.here)
    monkeypatch.setattr(openers, "open_split", lambda kind, line, *a, **k: seen.opened.append((kind, line)) or seen.status)
    return seen


def test_cli_edit_uses_a_split_when_not_on_a_tty_then_formats(pt, monkeypatch, capsys, split):
    path = write_todo(pt, "# Current\n\n- [x] a\n- [ ] b\n")
    calls = []
    monkeypatch.setattr(pt.subprocess, "call", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))
    code, out, _ = run(pt, monkeypatch, capsys, "edit")
    assert code == 0
    assert split.opened == [("auto", f"nvim {path.resolve()}")] and calls == []  # the built-in opener, not a helper of the author's
    assert path.read_text() == "# Current\n\n- [ ] b\n- [x] a\n"  # fmt ran after the editor closed


# ---- sort, start without a selector, up-next

SORTABLE = """\
# Current

- [x] shipped
- [ ] c task
- [ ] a task
- [-] doing
- [ ] b task

# Backlog

- [ ] z later
- [ ] y later
"""


def tasks_in(text):
    return [line for line in text.splitlines() if line.startswith("- [")]


# `sorted` stands in for the browser session: any permutation of the lines will do.


def test_sort_ranks_only_the_new_tasks_and_keeps_in_progress_first_and_done_last(pt):
    out = "\n".join(pt.do_fmt(lines_of(SORTABLE), rank=sorted))
    assert tasks_in(out) == [
        "- [-] doing",
        "- [ ] a task",
        "- [ ] b task",
        "- [ ] c task",
        "- [x] shipped",
        "- [ ] y later",
        "- [ ] z later",
    ]


def test_sort_hands_the_ranker_each_sections_new_tasks_in_file_order(pt):
    calls = []
    pt.do_fmt(lines_of(SORTABLE), rank=lambda items: calls.append(items) or items)
    assert calls == [["- [ ] c task", "- [ ] a task", "- [ ] b task"], ["- [ ] z later", "- [ ] y later"]]


def test_sort_can_be_limited_to_one_section(pt):
    calls = []
    out = pt.do_fmt(lines_of(SORTABLE), rank=lambda items: calls.append(items) or sorted(items), only="Backlog")
    assert len(calls) == 1 and calls[0][0] == "- [ ] z later"
    assert tasks_in("\n".join(out))[:5] == ["- [x] shipped", "- [ ] c task", "- [ ] a task", "- [-] doing", "- [ ] b task"]


def test_sort_keeps_a_trailing_space_without_calling_it_an_edit(pt):
    # the engine strips every line it writes; a task with a trailing space must not read as one removed and one added
    lines = ["# Current", "", "- [ ] a ", "- [ ] b"]
    edits = []
    out = pt.do_fmt(lines, rank=lambda items: [i.strip() for i in reversed(items)], edits=edits)
    assert out == ["# Current", "", "- [ ] b", "- [ ] a "] and edits == []


def test_sort_keeps_equal_lines_both_when_the_ranking_is_only_a_reordering(pt):
    edits = []
    out = pt.do_fmt(["# Current", "", "- [ ] b", "- [ ] a", "- [ ] b"], rank=sorted, edits=edits)
    assert out == ["# Current", "", "- [ ] a", "- [ ] b", "- [ ] b"] and edits == []


# What `sorter` hands back when the options were edited with its `[e]` key (Decide's ADR 0004): the lines it was given,
# reworded, dropped or added, in the order the sort ended with. The fakes below return that.


def test_sort_writes_the_options_edited_with_e_in_the_order_given_and_records_the_change(pt):
    edits = []

    def edited(items):
        assert items == ["- [ ] c task", "- [ ] a task", "- [ ] b task"]
        return ["- [ ] a task", "- [ ] new idea", "- [ ] b task reworded"]  # c dropped, one added, b reworded

    out = pt.do_fmt(lines_of(SORTABLE), rank=lambda items: edited(items) if len(items) == 3 else sorted(items), edits=edits)
    assert tasks_in("\n".join(out)) == [
        "- [-] doing",
        "- [ ] a task",
        "- [ ] new idea",
        "- [ ] b task reworded",
        "- [x] shipped",
        "- [ ] y later",
        "- [ ] z later",
    ]
    assert edits == [("Current", ["- [ ] c task", "- [ ] b task"], ["- [ ] new idea", "- [ ] b task reworded"])]


def test_sort_applies_an_edit_to_its_own_section_only(pt):
    edits = []
    backlog = ["- [ ] z later", "- [ ] y later"]
    out = pt.do_fmt(lines_of(SORTABLE), rank=lambda items: ["- [ ] z later", "- [ ] z later too"] if items == backlog else sorted(items), edits=edits)
    assert tasks_in("\n".join(out)) == [
        "- [-] doing",
        "- [ ] a task",
        "- [ ] b task",
        "- [ ] c task",
        "- [x] shipped",
        "- [ ] z later",
        "- [ ] z later too",
    ]
    assert edits == [("Backlog", ["- [ ] y later"], ["- [ ] z later too"])]


def test_sort_accepts_an_edit_that_leaves_one_task(pt):
    out = pt.do_fmt(lines_of(SORTABLE), rank=lambda items: items[:1], only="Current")
    assert tasks_in("\n".join(out))[:3] == ["- [-] doing", "- [ ] c task", "- [x] shipped"]


def test_sort_refuses_a_result_with_no_task_at_all(pt):
    # a cancelled sort writes no file, or an empty one: that is not "the user deleted everything"
    for nothing in ([], [""], ["  "]):
        with pytest.raises(pt.TodoError, match="returned no tasks; nothing was written"):
            pt.do_fmt(lines_of(SORTABLE), rank=lambda items: nothing)


@pytest.mark.parametrize(
    "bad",
    ["# a heading", "- [x] already done", "- [-] in progress", "- [b] held", "bare text, no checkbox", "- [ ]", "- [ ] "],
)
def test_sort_refuses_an_edit_that_adds_a_line_that_is_not_an_open_task(pt, bad):
    with pytest.raises(pt.TodoError, match="not an open task.*nothing was written.*edit made with \\[e\\] is not kept") as err:
        pt.do_fmt(lines_of(SORTABLE), rank=lambda items: [*items[:-1], bad])
    assert repr(bad.strip()) in str(err.value) or bad.strip() == ""


def test_cli_sort_writes_an_edited_list_and_says_what_changed(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: ["- [ ] z later too", "- [ ] z later"] if "z later" in items[0] else sorted(items)[1:] + ["- [ ] brand new"])
    code, out, _ = run(pt, monkeypatch, capsys, "sort")
    assert code == 0 and "sorted" in out
    assert "options edited with [e] (Current): 1 removed, 1 added" in out
    assert "  removed: - [ ] a task" in out and "  added:   - [ ] brand new" in out
    assert "options edited with [e] (Backlog): 1 removed, 1 added" in out and "  added:   - [ ] z later too" in out
    assert tasks_in(path.read_text()) == [
        "- [-] doing",
        "- [ ] b task",
        "- [ ] c task",
        "- [ ] brand new",
        "- [x] shipped",
        "- [ ] z later too",
        "- [ ] z later",
    ]


def test_cli_sort_refuses_a_bad_edit_and_leaves_the_file_alone(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    before = path.read_text()
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: [*items[:-1], "# not a task"])
    code, _, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "nothing was written" in err and "'# not a task'" in err
    assert path.read_text() == before


def test_cli_sort_lists_the_e_edits_even_when_the_file_changed_meanwhile(pt, monkeypatch, capsys):
    # the edit lives only in the answer: the refusal must leave a record of it and not claim it is remembered
    path = write_todo(pt, SORTABLE)

    def rank_while_editing(items):
        path.write_text(path.read_text() + "- [ ] added in nvim\n")
        return [*items[:-1], "- [ ] typed in the e editor"]

    monkeypatch.setattr(pt, "human_sort", lambda limit, top: rank_while_editing)
    code, out, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "  added:   - [ ] typed in the e editor" in out
    assert "changed while you were sorting" in err and "the [e] edits listed above are not" in err
    assert "typed in the e editor" not in path.read_text()


def test_cli_sort_lists_the_e_edits_of_a_section_when_a_later_one_is_refused(pt, monkeypatch, capsys):
    # Current is edited with [e], then Backlog is quit at its first question (an empty answer): nothing is written, and
    # the record of the Current edit must not go with it
    path = write_todo(pt, SORTABLE)
    before = path.read_text()
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: [] if "z later" in items[0] else [*items[:-1], "- [ ] typed in the e editor"])
    code, out, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "  added:   - [ ] typed in the e editor" in out
    assert "returned no tasks; nothing was written" in err and "the [e] edits listed above are not kept" in err
    assert path.read_text() == before


def test_cli_sort_adds_no_e_note_to_a_refusal_when_nothing_was_edited(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: [])
    code, out, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "returned no tasks" in err and "[e]" not in err and "[e]" not in out


def test_cli_sort_says_nothing_about_edits_when_there_were_none(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    code, out, _ = run(pt, monkeypatch, capsys, "sort")
    assert code == 0 and "[e]" not in out


def test_human_sort_runs_f_sort_human_through_files(pt, monkeypatch):
    seen = {}

    def fake_run(argv):
        seen["argv"] = argv
        items = Path(argv[-1]).read_text().splitlines()
        Path(argv[argv.index("-o") + 1]).write_text("\n".join(reversed(items)) + "\n")
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    assert pt.human_sort(120, 7)(["- [ ] a", "- [ ] b"]) == ["- [ ] b", "- [ ] a"]
    assert seen["argv"][0].endswith("sorter") and seen["argv"][1:5] == ["-l", "tasks", "--limit", "120"]
    # only the best `top` ranked, and no question spent ordering the rest (ADR-208): ,mtt's Backlog sort asks less
    assert seen["argv"][5:8] == ["--top", "7", "--top-only"]
    # in 4 pieces, so two questions in a row are about two tasks (ADR-214); --shards needs --top-only before it
    assert seen["argv"][8:10] == ["--shards", "4"] and pt.SORT_SHARDS == 4
    assert seen["argv"][10] == "-o" and seen["argv"][-1].endswith("tasks.txt") and len(seen["argv"]) == 13


def test_sort_top_fills_fifteen_with_currents_open_tasks_and_ranks_three_at_least(pt):
    def current(*statuses):
        return ["# Current", "", *(f"- [{s}] task {i}" for i, s in enumerate(statuses)), "", "# Backlog", "", "- [ ] later"]

    assert (pt.SORT_SHOWN, pt.SORT_TOP_MIN) == (15, 3)
    assert pt.sort_top(["# Backlog", "", "- [ ] later"]) == 15  # no Current: nothing shown above the Backlog
    assert pt.sort_top(current()) == 15
    assert pt.sort_top(current("-", "b", " ", " ", " ")) == 10  # [-], [b] and [ ] are open
    assert pt.sort_top(current(*" " * 12)) == 3 and pt.sort_top(current(*" " * 13)) == 3  # the floor
    assert pt.sort_top(current(" ", "x", "f", "m", "w")) == 14  # a finished line is no work left in Current


def test_sort_help_says_how_many_are_ranked_and_the_rest_in_no_order(pt):
    doc = " ".join(pt.__doc__.split())  # the lines wrap differently in the package
    assert "Current is ranked in full; in the Backlog only the best 15 minus Current's open tasks (3 at least)" in doc
    assert "are ranked exactly, the rest follow in no order" in doc


def test_human_sort_with_no_top_ranks_all_the_tasks_it_is_given(pt, monkeypatch):
    seen = []

    def fake_run(argv):
        seen.append(argv)
        Path(argv[argv.index("-o") + 1]).write_text(Path(argv[-1]).read_text())
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    pt.human_sort(120, None)([f"- [ ] t{i}" for i in range(5)])
    pt.human_sort(120, 4)([f"- [ ] t{i}" for i in range(5)])
    # --shards needs --top-only before it, so a full ranking is `--top <as many as the tasks>` with the same flags
    assert [a[5:8] for a in seen] == [["--top", "5", "--top-only"], ["--top", "4", "--top-only"]]
    assert all(a[8:10] == ["--shards", "4"] for a in seen)


def test_cli_sort_ranks_current_in_full_and_the_backlog_with_what_current_leaves(pt, monkeypatch, capsys):
    # ADR-075's case: 8 open in Current and none in progress. The old N, 15 - 8 = 7, left one task of Current in no order.
    current = "".join(f"- [ ] c{i}\n" for i in range(8))
    backlog = "".join(f"- [ ] b{i}\n" for i in range(20))
    write_todo(pt, f"# Current\n\n{current}\n# Backlog\n\n{backlog}")
    calls = []
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: calls.append((limit, top)) or sorted)
    assert run(pt, monkeypatch, capsys, "sort")[0] == 0
    assert calls == [(pt.SORT_LIMIT, None), (pt.SORT_LIMIT, 7)]  # Current first, in full; the Backlog's N is 15 - 8


def test_cli_sort_asks_for_a_sorter_only_for_the_sections_it_ranks(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [ ] only one\n\n# Backlog\n\n- [ ] z\n- [ ] y\n")
    calls = []
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: calls.append(top) or sorted)
    assert run(pt, monkeypatch, capsys, "sort")[0] == 0
    assert calls == [14]  # Current has one open task: nothing to rank, so no sorter for it; the Backlog's N is 15 - 1
    calls.clear()
    assert run(pt, monkeypatch, capsys, "sort", "Current")[0] == 0 and calls == []  # nothing to rank in the one section asked for


def test_human_sort_failures_are_clean_errors(pt, monkeypatch):
    monkeypatch.setattr(pt.subprocess, "run", lambda argv: type("Done", (), {"returncode": 3})())
    with pytest.raises(pt.TodoError, match="exited 3"):
        pt.human_sort()(["- [ ] a"])
    monkeypatch.setattr(pt.subprocess, "run", lambda argv: type("Done", (), {"returncode": 0})())
    with pytest.raises(pt.TodoError, match="left no result"):
        pt.human_sort()(["- [ ] a"])


def test_cli_sort_writes_the_ranked_file_and_shows_the_head(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    code, out, _ = run(pt, monkeypatch, capsys, "sort")
    assert code == 0 and "sorted" in out and "proj: 1 in progress" in out
    assert tasks_in(path.read_text())[:4] == ["- [-] doing", "- [ ] a task", "- [ ] b task", "- [ ] c task"]


def test_cli_sort_passes_the_limit_and_rejects_an_unknown_section(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    limits = []
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: limits.append((limit, top)) or sorted)
    assert run(pt, monkeypatch, capsys, "sort", "Backlog", "--limit", "45")[0] == 0
    assert limits == [(45, 11)]  # Current holds 4 open tasks and a [x]: 15 - 4 are ranked
    code, _, err = run(pt, monkeypatch, capsys, "sort", "Nope")
    assert code == 1 and "no section 'Nope'" in err


def test_cli_sort_does_not_overwrite_edits_made_while_you_were_ranking(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)

    def rank_while_editing(items):
        path.write_text(path.read_text() + "- [ ] added in nvim\n")
        return sorted(items)

    monkeypatch.setattr(pt, "human_sort", lambda limit, top: rank_while_editing)
    code, _, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "changed while you were sorting" in err
    assert path.read_text().endswith("- [ ] added in nvim\n") and "- [ ] c task\n- [ ] a task" in path.read_text()


def test_cli_sort_refuses_while_another_sort_of_the_list_holds_its_lock(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    inbox_file(pt, "waiting.md", "- [ ] from elsewhere\n")
    ranked = []
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: ranked.append(1) or sorted)
    with pt.sort_lock(path):  # the first sort, still waiting for the user
        code, out, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and f"another sort of {path} is running (pid {os.getpid()}); nothing was written" in err
    assert not ranked and "imported" not in out and "sorted" not in out
    assert path.read_text() == SORTABLE and (pt.proj / "todo.d" / "waiting.md").exists()  # not even the inbox import ran
    code, out, _ = run(pt, monkeypatch, capsys, "sort")  # the first one is done: the lock is free
    # one rank per section with two or more open tasks (Current's own N, since ADR-075's amendment, and the Backlog's)
    assert code == 0 and ranked == [1, 1] and "imported 1 task(s)" in out and "from elsewhere" in path.read_text()


def test_cli_sort_check_refuses_while_another_sort_holds_the_lock_and_touches_nothing(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    inbox_file(pt, "waiting.md", "- [ ] from elsewhere\n")
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: pytest.fail("--check ranks nothing"))
    with pt.sort_lock(path):  # a sort from a shell, waiting for the user
        lock = next((pt.STATE_DIR / pt.SORT_LOCKS).iterdir())
        lock.write_text("4242\n")
        code, out, err = run(pt, monkeypatch, capsys, "sort", "--check")
        assert lock.read_text() == "4242\n"  # the probe names the holder, it does not take its place in the file
    assert code == 1 and f"another sort of {path} is running (pid 4242); nothing was written" in err and "no sort" not in out
    assert path.read_text() == SORTABLE and (pt.proj / "todo.d" / "waiting.md").exists()  # the inbox stays, nothing is formatted


def test_cli_sort_check_is_quiet_about_a_free_list_needs_no_sorter_and_leaves_the_lock_free(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "SORT_HUMAN", None)  # `sort` itself would refuse: no sorter is set
    assert run(pt, monkeypatch, capsys, "sort")[0] == 1
    code, out, err = run(pt, monkeypatch, capsys, "sort", "--check")
    assert code == 0 and out.strip() == f"no sort of {path} is running" and err == ""
    lock = next((pt.STATE_DIR / pt.SORT_LOCKS).iterdir())
    lock.write_text("4242\n")
    assert run(pt, monkeypatch, capsys, "sort", "--check")[0] == 0
    assert lock.read_text() == "4242\n" and path.read_text() == SORTABLE  # a probe of a free lock writes no pid either
    with pt.sort_lock(path):  # and it let go: a real sort can take it
        pass


def test_cli_sort_check_says_when_the_lock_cannot_be_taken(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    pt.STATE_DIR.mkdir(parents=True)
    (pt.STATE_DIR / pt.SORT_LOCKS).write_text("a file where the folder should be")
    code, _, err = run(pt, monkeypatch, capsys, "sort", "--check")
    assert code == 1 and "cannot take the sort lock" in err  # a guard that turns itself off would hide the overlap (ADR-074)


def test_cli_sort_refusal_names_no_pid_when_the_lock_file_holds_none(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    with pt.sort_lock(path):
        next((pt.STATE_DIR / pt.SORT_LOCKS).iterdir()).write_text("")  # the one lock file: a holder that wrote no pid (yet)
        code, _, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and f"another sort of {path} is running; nothing was written" in err


def test_cli_sort_lock_is_per_list_and_keeps_the_project_folder_clean(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    other = pt.HOME / "other"
    other.mkdir()
    (other / "TODO.md").write_text(SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    with pt.sort_lock(path):
        assert run(pt, monkeypatch, capsys, "sort", cwd=other)[0] == 0  # another list sorts meanwhile
        assert run(pt, monkeypatch, capsys, "sort")[0] == 1  # this one does not
    assert sorted(f.name for f in pt.proj.iterdir()) == ["TODO.md", "sub"]  # the lock is in STATE_DIR, out of `git status`
    assert len(list((pt.STATE_DIR / pt.SORT_LOCKS).iterdir())) == 2


def test_cli_sort_lock_is_one_per_list_whatever_the_section_or_the_path_spelled(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    (pt.proj / "sub" / "alias").symlink_to(pt.proj)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    with pt.sort_lock(pt.proj / "sub" / "alias" / "TODO.md"):  # the same file by another way in
        assert run(pt, monkeypatch, capsys, "sort", "Backlog")[0] == 1  # a sort of one section spoils the other's write too


def test_cli_sort_lock_is_released_when_the_sort_fails_or_is_refused(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: [])  # a result with no task: refused
    assert run(pt, monkeypatch, capsys, "sort")[0] == 1
    assert run(pt, monkeypatch, capsys, "sort", "Nope")[0] == 1  # an unknown section
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    assert run(pt, monkeypatch, capsys, "sort")[0] == 0  # neither left the lock behind
    with pt.sort_lock(path):
        pass  # and it is free after a good one too


def test_cli_sort_says_when_the_lock_cannot_be_taken(pt, monkeypatch, capsys):
    write_todo(pt, SORTABLE)
    pt.STATE_DIR.mkdir(parents=True)
    (pt.STATE_DIR / pt.SORT_LOCKS).write_text("a file where the folder should be")
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    code, _, err = run(pt, monkeypatch, capsys, "sort")
    assert code == 1 and "cannot take the sort lock" in err and "nothing was written" in err


# ---- the write lock: commands that change one list at the same time queue, none loses another's change


def hold_write_lock(pt, path):
    """The write lock of `path` taken as another process would hold it (a raw flock, so the in-process nesting rule does not apply); -> its fd."""
    fd = pt.open_lock(pt.WRITE_LOCKS, path, "write")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.ftruncate(fd, 0)
    os.write(fd, b"4242\n")
    return fd


def tn_env(pt):
    return {**os.environ, "HOME": str(pt.HOME), "PTODO_STATE_DIR": str(pt.STATE_DIR), "PTODO_SIMILAR": "off", "PTODO_ACTION": "off"}


def test_write_lock_refuses_after_the_wait_naming_the_holder_and_writes_nothing(pt, monkeypatch, capsys):
    path = write_todo(pt)
    before = path.read_bytes()
    monkeypatch.setenv("PTODO_WRITE_WAIT", "0.05")
    fd = hold_write_lock(pt, path)
    try:
        code, out, err = run(pt, monkeypatch, capsys, "start", "later one")
    finally:
        os.close(fd)
    assert code == 1 and f"{path} is being written by another command (pid 4242); nothing was written" in err
    assert path.read_bytes() == before and not list(pt.proj.glob("TODO.md*.tmp"))
    code, out, _ = run(pt, monkeypatch, capsys, "start", "later one")  # the holder is gone: the lock is free
    assert code == 0 and "started: later one" in out


def test_write_lock_makes_a_command_wait_for_the_holder_then_run(pt):
    path = write_todo(pt)
    fd = hold_write_lock(pt, path)
    proc = subprocess.Popen([*TN_TODO, "start", "later one"], cwd=pt.proj, env=tn_env(pt), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(0.5)
        assert proc.poll() is None  # waiting, not refused (the wait is 30 s)
        assert path.read_text() == SAMPLE
    finally:
        os.close(fd)  # the holder is done
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0 and "started: later one" in out, err
    assert "- [-] later one" in path.read_text()


def test_write_lock_is_per_list_and_lives_in_the_state_folder(pt, monkeypatch, capsys):
    path = write_todo(pt)
    other = pt.HOME / "other"
    other.mkdir()
    (other / "TODO.md").write_text(SAMPLE)
    monkeypatch.setenv("PTODO_WRITE_WAIT", "0.05")
    fd = hold_write_lock(pt, path)
    try:
        assert run(pt, monkeypatch, capsys, "start", "later one", cwd=other)[0] == 0  # another list is not held up
        assert run(pt, monkeypatch, capsys, "start", "later one")[0] == 1  # this one is
    finally:
        os.close(fd)
    assert sorted(f.name for f in pt.proj.iterdir()) == ["TODO.md", "sub"]  # nothing lock-like in the project
    assert len(list((pt.STATE_DIR / pt.WRITE_LOCKS).iterdir())) == 2


def test_write_lock_nested_in_one_process_does_not_wait_for_itself(pt):
    path = write_todo(pt)
    with pt.write_lock(path):
        with pt.write_lock(path):  # `import_inbox` inside a held lock, say
            pass
        with pytest.raises(BlockingIOError):  # the outer one is still held after the inner one ends
            other = pt.open_lock(pt.WRITE_LOCKS, path, "write")
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(other)
    other = pt.open_lock(pt.WRITE_LOCKS, path, "write")  # free again once it ends
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(other)


def test_write_lock_is_released_when_the_change_fails(pt, monkeypatch, capsys):
    path = write_todo(pt)
    assert run(pt, monkeypatch, capsys, "start", "no such task")[0] == 1  # fn refuses inside the lock
    with pytest.raises(RuntimeError):
        pt.mutate(path, lambda lines: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pt.WRITES_HELD == set()
    monkeypatch.setenv("PTODO_WRITE_WAIT", "0.05")
    assert run(pt, monkeypatch, capsys, "start", "later one")[0] == 0


def test_sort_holds_the_write_lock_only_for_its_last_check_and_write(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    monkeypatch.setenv("PTODO_WRITE_WAIT", "0.05")
    during = []

    def ranker(limit, top):
        def rank(items):
            fd = pt.open_lock(pt.WRITE_LOCKS, path, "write")  # a command that changes the list while the user compares
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                during.append("free")
            except BlockingIOError:
                during.append("held")
            finally:
                os.close(fd)
            return sorted(items)

        return rank

    monkeypatch.setattr(pt, "human_sort", ranker)
    assert run(pt, monkeypatch, capsys, "sort")[0] == 0
    assert during and set(during) == {"free"}
    # and a command that holds it when the ranking ends is waited for, then refused: sort never writes over it
    hold = []  # the sorter may be asked once per section: the other command takes the lock the first time only
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: lambda items: (hold or hold.append(hold_write_lock(pt, path)), sorted(items))[1])
    before = path.read_bytes()
    code, _, err = run(pt, monkeypatch, capsys, "sort")
    for fd in hold:
        os.close(fd)
    assert code == 1 and "is being written by another command" in err and path.read_bytes() == before


def test_write_lines_leaves_no_temp_file_when_the_rename_fails(pt, monkeypatch):
    path = write_todo(pt)
    before = path.read_bytes()

    def fail(self, target):
        raise OSError("disk gone")

    monkeypatch.setattr(pt.Path, "replace", fail)
    with pytest.raises(OSError):
        pt.write_lines(path, ["# Current", "", "- [ ] x", "", "# Backlog"])
    assert path.read_bytes() == before and not list(pt.proj.glob("TODO.md*.tmp"))


def test_parallel_commands_on_one_list_lose_no_change_and_leave_no_temp_file(pt):
    # 90 processes at once: before the lock, about a quarter died on the shared TODO.md.tmp and as many again exited 0 with their change lost
    n = 30
    tasks = "".join(f"- [ ] area: job-{i:03d}-x\n" for i in range(n))
    path = write_todo(pt, f"# Current\n\n# Backlog\n\n{tasks}")
    env = tn_env(pt)
    procs = []
    for i in range(n):
        procs.append(subprocess.Popen([*TN_TODO, "start", f"job-{i:03d}-x"], cwd=pt.proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        procs.append(subprocess.Popen([*TN_TODO, "add", f"area: added-{i:03d}-y"], cwd=pt.proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        procs.append(subprocess.Popen([*TN_TODO, "add", "--inbox", f"area: queued-{i:03d}-z"], cwd=pt.proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    results = [(p.communicate(timeout=120), p.returncode) for p in procs]
    assert [(err, rc) for (_, err), rc in results if rc] == []
    assert subprocess.run([*TN_TODO, "import"], cwd=pt.proj, env=env, capture_output=True).returncode == 0  # what the inbox still holds
    text = path.read_text()
    assert text.count("- [-] ") == n and text.count("added-") == n and text.count("queued-") == n
    assert len([line for line in text.splitlines() if line.startswith("- [")]) == 3 * n
    assert not list(pt.proj.glob("TODO.md*.tmp")) and not list((pt.proj / "todo.d").glob("*.md"))


def test_sort_help_says_one_sort_of_a_list_at_a_time_and_the_four_pieces(pt):
    doc = " ".join(pt.__doc__.split())  # the lines wrap differently in the package
    assert "One sort of a list at a time" in doc and "naming the first one's pid" in doc
    assert "--shards 4" in doc


def test_edit_uses_a_split_inside_a_claude_session_even_with_a_tty(pt, monkeypatch, capsys, split):
    write_todo(pt, "# Current\n\n- [ ] a\n")
    calls = []
    monkeypatch.setattr(pt.subprocess, "call", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr("sys.stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setenv("EDITOR", "myeditor")
    monkeypatch.setenv("CLAUDECODE", "1")
    run(pt, monkeypatch, capsys, "edit")
    assert len(split.opened) == 1 and calls == []
    monkeypatch.delenv("CLAUDECODE")
    run(pt, monkeypatch, capsys, "edit")
    assert calls[0][0] == "myeditor" and len(split.opened) == 1  # a real terminal outside Claude edits in place


def test_edit_run_by_claude_edits_in_place_when_there_is_no_terminal_to_split(pt, monkeypatch, capsys, split):
    path = write_todo(pt, "# Current\n\n- [ ] a\n")
    calls = []
    split.here = False  # headless, or an iTerm2 id no terminal started: `usable` says no
    monkeypatch.setattr(pt.subprocess, "call", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setenv("EDITOR", "myeditor")
    run(pt, monkeypatch, capsys, "edit")
    assert calls == [["myeditor", str(path.resolve())]] and split.opened == []


def test_edit_says_so_when_the_split_does_not_open_and_still_formats(pt, monkeypatch, capsys, split):
    path = write_todo(pt, "# Current\n\n- [x] a\n- [ ] b\n")
    split.status = 2  # the opener's exit code for "cannot open here"; it has printed why itself
    monkeypatch.setattr(pt.subprocess, "call", lambda argv: pytest.fail("no editor may run in place"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code, out, err = run(pt, monkeypatch, capsys, "edit")
    assert code == 0 and "the split did not open: no editor ran" in err
    assert path.read_text() == "# Current\n\n- [ ] b\n- [x] a\n"


def test_start_without_a_selector_takes_the_first_new_task(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] b\n- [ ] c\n- [x] a\n\n# Backlog\n\n- [ ] d\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start")
    assert code == 0 and "started: b" in out
    assert path.read_text() == "# Current\n\n- [-] b\n- [ ] c\n- [x] a\n\n# Backlog\n\n- [ ] d\n"


def test_start_without_a_selector_falls_through_to_the_backlog(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [x] a\n\n# Backlog\n\n- [ ] d\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start")
    assert code == 0 and "started: d" in out
    assert path.read_text() == "# Current\n\n- [-] d\n- [x] a\n\n# Backlog\n"


def test_start_without_a_selector_starts_the_first_new_task_while_another_is_in_progress(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [-] a\n- [ ] b\n- [ ] c\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start")
    assert code == 0 and "started: b" in out
    assert tasks_in(path.read_text()) == ["- [-] b", "- [-] a", "- [ ] c"]
    code, out, _ = run(pt, monkeypatch, capsys, "start", "--only")  # the switch: c in, the other two back
    assert code == 0 and tasks_in(path.read_text()) == ["- [-] c", "- [ ] b", "- [ ] a"]


def test_start_without_a_selector_needs_a_new_task(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [x] a\n- [f] b\n")
    code, _, err = run(pt, monkeypatch, capsys, "start")
    assert code == 1 and "nothing new to start" in err


def test_up_next_prints_what_is_in_progress_else_the_first_new_task(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [x] a\n- [ ] b\n- [-] c\n- [-] d\n\n# Backlog\n\n- [ ] e\n")
    assert run(pt, monkeypatch, capsys, "up-next")[1].splitlines() == ["  2. [-] c", "  3. [-] d"]
    path.write_text("# Current\n\n- [x] a\n- [ ] b\n\n# Backlog\n\n- [ ] e\n")
    assert run(pt, monkeypatch, capsys, "up-next")[1].splitlines() == ["  1. [ ] b"]
    path.write_text("# Current\n\n- [x] a\n\n# Backlog\n\n- [ ] e\n")
    assert run(pt, monkeypatch, capsys, "up-next")[1].splitlines() == ["  1. [ ] e  (Backlog)"]
    path.write_text("# Current\n\n- [x] a\n")
    code, out, _ = run(pt, monkeypatch, capsys, "up-next")
    assert code == 0 and out.strip() == "(nothing open)"


# ---- the inbox (todo.d/ next to TODO.md)


def inbox_file(pt, name, content, age=0):
    """What a writer other than s.todo left in todo.d/, `age` seconds old so the order is fixed."""
    folder = pt.proj / "todo.d"
    folder.mkdir(exist_ok=True)
    f = folder / name
    f.write_bytes(content if isinstance(content, bytes) else content.encode())
    stamp = time.time() - age
    os.utime(f, (stamp, stamp))
    return f


def test_add_inbox_queues_a_file_and_leaves_the_list_alone(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "add", "--inbox", "--current", "from elsewhere")
    assert code == 0 and "queued in todo.d/ for Current: from elsewhere" in out
    assert path.read_text() == SAMPLE
    (f,) = pt.inbox_files(path)
    assert f.read_text() == "# Current\n\n- [ ] from elsewhere\n"
    assert not list((pt.proj / "todo.d").glob("*.tmp"))  # the temp name is gone after the rename


def long_text(line_length):
    """Task text that makes the whole `- [ ] ` line `line_length` characters."""
    return "x" * (line_length - len("- [ ] "))


def test_add_refuses_a_line_over_the_limit_and_writes_nothing(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", long_text(pt.LINE_MAX + 1))
    assert code == 1 and out == ""
    assert f"{pt.LINE_MAX + 1} characters" in err and f"limit is {pt.LINE_MAX}" in err and "split" in err
    assert path.read_text() == SAMPLE and not (pt.proj / "todo.d").exists()


def test_add_takes_a_line_of_exactly_the_limit(pt, monkeypatch, capsys):
    path = write_todo(pt)
    text = long_text(pt.LINE_MAX)
    assert run(pt, monkeypatch, capsys, "add", text)[0] == 0
    assert f"- [ ] {text}\n" in path.read_text()


def test_the_limit_counts_the_words_the_shell_split_the_text_into(pt, monkeypatch, capsys):
    write_todo(pt)
    words = ["word"] * 50 + ["end"]  # `s.todo add word word ...` joins them with spaces: 253 characters, 259 with `- [ ] `
    assert run(pt, monkeypatch, capsys, "add", *words)[0] == 1


def test_add_inbox_and_current_obey_the_limit_too(pt, monkeypatch, capsys):
    write_todo(pt)
    for flags in (["--inbox"], ["--current"], ["--inbox", "--current"]):
        assert run(pt, monkeypatch, capsys, "add", *flags, long_text(pt.LINE_MAX + 1))[0] == 1
    assert not (pt.proj / "todo.d").exists()


def test_add_no_limit_keeps_a_long_task_as_it_is(pt, monkeypatch, capsys):
    """For a task the user wrote and t.delegate moves verbatim: the text must not change (t.delegate dedupes on it)."""
    path = write_todo(pt)
    text = long_text(pt.LINE_MAX * 2)
    assert run(pt, monkeypatch, capsys, "add", "--no-limit", text)[0] == 0
    assert run(pt, monkeypatch, capsys, "add", "--no-limit", "--inbox", text + "y")[0] == 0
    assert f"- [ ] {text}\n" in path.read_text()
    (f,) = pt.inbox_files(path)
    assert f.read_text() == f"# Backlog\n\n- [ ] {text}y\n"


# ---- add warns about a date label that breaks the ADR-006 shape (`area: YYYY-MM-DD[!?]: type: description`)

WELL_DATED = [  # ADR-006's Evidence lines, the ones that must read as dated
    "2026-12-02: deadline: renew passport",
    "2026-12-03!!: meeting: 14:30 review the plan with the team",
    "2026-12-06??: event: open day",
    "todonauta: 2026-12-15: deadline: reserve the PyPI names",
    "todonauta: docs: 2026-12-18!: deadline: first README draft",
]
NOT_DATED = [  # a date in the text or at the end, a version, no date at all: nothing to check
    "renew passport (due 2026-12-02)",
    "fix it by 2026-09-18",
    "nvim: 2026-12-02 broke it",
    "python: 3.11.2: bump",
    "s.todo: add: warn on a bad date",
    "write docs",
]
MISDATED = [  # (text, a piece of the reason)
    ("26-12-02: deadline: x", "`26-12-02` is not YYYY-MM-DD"),
    ("2026/12/02: deadline: x", "`2026/12/02` is not YYYY-MM-DD"),
    ("12/02/2026: deadline: x", "`12/02/2026` is not YYYY-MM-DD"),
    ("15.12.2026: deadline: x", "`15.12.2026` is not YYYY-MM-DD"),
    ("2026-12-2: deadline: x", "`2026-12-2` is not YYYY-MM-DD"),
    ("todonauta: 26-12-02: deadline: x", "`26-12-02` is not YYYY-MM-DD"),
    ("2026-12-02 deadline: x", "holds more than the date"),
    ("2026-12-02:: deadline: x", "holds more than the date"),
    ("2026-12-02T10:00: deadline: x", "holds more than the date"),
    ("2026-12-02: x", "no type after the date"),
    ("2026-12-02: reserve the names", "no type after the date"),
    ("2026-12-02: Meeting: x", "type `Meeting` must be one lowercase word"),
    ("2026-12-02: two words: x", "type `two words` must be one lowercase word"),
    ("2026-12-02: deadline:x", "followed by `: ` and a description"),
    ("2026-12-02: deadline:", "followed by `: ` and a description"),
    ("2026-12-02: deadline:  x", "missing or starts with a space"),
    ("2026-13-45: deadline: x", "2026-13-45 is not a real date"),
    ("2026-02-30: deadline: x", "2026-02-30 is not a real date"),
]


@pytest.mark.parametrize("text", WELL_DATED + NOT_DATED)
def test_dated_task_problem_is_none_for_a_well_shaped_or_undated_task(pt, text):
    assert pt.dated_task_problem(text) is None


@pytest.mark.parametrize(("text", "reason"), MISDATED)
def test_dated_task_problem_names_what_is_wrong_with_the_date_label(pt, text, reason):
    assert reason in pt.dated_task_problem(text)


def test_add_warns_on_stderr_about_a_bad_date_label_and_adds_the_task_as_written(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", "26-12-02: deadline: renew passport")
    assert code == 0 and out == "added to Backlog: 26-12-02: deadline: renew passport\n"  # stdout is what callers read
    assert "- [ ] 26-12-02: deadline: renew passport\n" in path.read_text()
    assert err.startswith("tn todo: warning: the date label breaks the dated shape: ") and "`26-12-02` is not YYYY-MM-DD" in err
    assert "ADR-" not in err  # the user reads it: the shape is named, not the project's notes
    assert "Shape: [area: ]YYYY-MM-DD[!!]: type: description" in err
    assert "added as written" in err and "2026-12-15: deadline: reserve the PyPI names" in err and "date +%F" in err


def test_add_says_nothing_about_a_well_shaped_dated_task_or_an_undated_one(pt, monkeypatch, capsys):
    write_todo(pt)
    for text in WELL_DATED + NOT_DATED:
        code, _, err = run(pt, monkeypatch, capsys, "add", "--current", "--not-duplicate", text)
        assert (code, err) == (0, ""), text


def test_add_warns_for_inbox_and_current_too_but_not_with_no_limit(pt, monkeypatch, capsys):
    """--inbox is a session handing a task over, so it is checked; --no-limit is a task the user wrote, moved as it is."""
    path = write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", "--inbox", "--current", "2026-12-02: Meeting: x")
    assert code == 0 and "queued in todo.d/ for Current" in out and "must be one lowercase word" in err
    (f,) = pt.inbox_files(path)
    assert f.read_text() == "# Current\n\n- [ ] 2026-12-02: Meeting: x\n"
    for flags in (["--inbox"], []):
        code, _, err = run(pt, monkeypatch, capsys, "add", "--no-limit", *flags, "26-12-02: deadline: moved as it is")
        assert (code, err) == (0, "")


def test_add_gives_no_date_warning_when_it_refuses_the_task(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", "26-12-02: " + long_text(pt.LINE_MAX))
    assert code == 1 and out == "" and "characters" in err and "ADR-006" not in err


NON_ACTION = [  # (text, the opener): a headline no action starts with, a problem or a noun phrase that can read as a wish
    ("the module docstring says x", "the"),
    ("cli: picker: the module docstring says a blank cell is no TODO.md", "the"),
    ("FaustiMode: auto: close: a late pick of iTerm2 can land after the second look", "a"),
    ("tool: an empty label leaves a stray colon", "an"),
    ("s.todo start: it demotes every other [-]", "it"),
    ("s.todo: delegate: its recurring skip keeps exploratory tasks from leaving", "its"),
    ("this fails when the list is empty", "this"),
    ("that case reads as a date", "that"),
    ("these tasks share one rank", "these"),
    ("those two lines repeat", "those"),
    ("s.todo: add: there is no check for a verb", "there"),
    ("s.todo: add: no Haiku check in a .noindex project", "no"),
    ("cli: THE docstring is wrong", "the"),  # case does not matter
    ("cli: it's slow on a big list", "it"),  # `it's` opens with `it`
    ("cli: `the` docstring", "the"),  # a quote or backtick before the word
    ("cli: It, again, fails", "it"),  # punctuation after it
]
ACTIONS = [  # no warning: a verb opens, or the opener is not one of ours
    "fix the module docstring",
    "cli: picker: fix the module docstring",
    "retire send-main",
    "statusbar: probe a Format.HTML component",
    "t.delegate: dedupe against a [b] copy",
    "cli: shims: once tn exists, make ~/bin/s.todo a shim",  # a lead-in clause, then the verb
    "cli: when proj becomes a shim, replace the completion",
    "cli: no-op the hook",  # `no-op` is a verb
    "docs: A/B test the picker",  # `A/B` is no `a`
    "UTF-8 and SQL-92 still read as ticket ids",  # a problem that opens with a noun: not caught, by design
    "Evaluate: the picker idea",  # the label is the verb
    "Evaluate: highlight-ing/mcp-bundler: A microservice for bundling MCP servers",  # ... and it need not be the last label
    "Learning: Learn: a SQL window function",
    "Learn: a SQL window function +",
    "2026-12-15: meeting: the quarterly review",  # a dated task is an event
    "todonauta: 2026-12-15!: deadline: a first README draft",
]


@pytest.mark.parametrize(("text", "word"), NON_ACTION)
def test_non_action_opener_names_the_word_a_headline_opens_with_when_no_action_does(pt, text, word):
    assert pt.non_action_opener(text) == word


@pytest.mark.parametrize("text", ACTIONS)
def test_non_action_opener_is_none_for_an_action_a_dated_task_or_a_noun_opener(pt, text):
    assert pt.non_action_opener(text) is None


def test_add_warns_on_stderr_about_a_headline_that_opens_with_no_verb_and_adds_the_task_as_written(pt, monkeypatch, capsys):
    path = write_todo(pt)
    text = "cli: picker: the module docstring says a blank cell is no TODO.md"
    code, out, err = run(pt, monkeypatch, capsys, "add", text)
    assert code == 0 and out == f"added to Backlog: {text}\n"  # stdout is what callers read
    assert f"- [ ] {text}\n" in path.read_text()
    assert err.startswith("tn todo: warning: the headline of `cli: picker: the module docstring says a blank cell is no TO…` starts with `the`")
    assert "read as a problem or a state" in err and "added as written" in err and "start with a verb" in err
    assert "ADR-" not in err  # the user reads it: the rule is named, not the project's notes


def test_add_says_nothing_about_a_headline_that_starts_with_a_verb(pt, monkeypatch, capsys):
    write_todo(pt)
    for text in ACTIONS:
        code, _, err = run(pt, monkeypatch, capsys, "add", "--current", "--not-duplicate", text)
        assert (code, err) == (0, ""), text


def test_add_warns_for_inbox_and_current_too_about_a_headline_with_no_verb_but_not_with_no_limit(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", "--inbox", "--current", "a late pick can land")
    assert code == 0 and "queued in todo.d/ for Current" in out and "starts with `a`" in err
    (f,) = pt.inbox_files(path)
    assert f.read_text() == "# Current\n\n- [ ] a late pick can land\n"
    for flags in (["--inbox"], []):
        code, _, err = run(pt, monkeypatch, capsys, "add", "--no-limit", *flags, "the picker draws a dot")
        assert (code, err) == (0, "")


def test_add_gives_no_verb_warning_when_it_refuses_the_task(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", "the " + long_text(pt.LINE_MAX))
    assert code == 1 and out == "" and "characters" in err and "start with a verb" not in err


def test_add_sorted_warns_about_each_headline_with_no_verb(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_record(pt, monkeypatch)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--sorted", "a: the picker draws a dot", "b: fix the picker", "c: no lock")
    assert code == 0 and err.count("start with a verb") == 2 and "starts with `the`" in err and "starts with `no`" in err


def fake_action_model(pt, monkeypatch, answer=None, local="down", action="auto", similar="off", similar_answer="ANSWER: NONE"):
    """Stand in for the judges of `add`'s action check (ADR-067, amended 2026-12-09), told apart from the similar-task check by
    the question each is asked. `claude -p` replies with `answer` (a string, or a dict with `answer`, `returncode`, `raises`);
    `local_llm ask` with `local` (the same, `"down"` for a failed call, None when it must not be asked). Either, when
    None, fails the test if it is asked. The similar-task check, when on, is answered `similar_answer` and not recorded;
    `sorter --record` succeeds. `action` and `similar` are PTODO_ACTION and PTODO_SIMILAR (None leaves it unset).
    Returns the calls made for the action question: (command, stdin), `.kwargs` their keyword arguments."""
    calls = Calls()

    def reply_of(spec):
        if spec == "down":
            return {"returncode": 1}
        return spec if isinstance(spec, dict) or spec is None else {"answer": spec}

    def fake_run(cmd, input=None, **kwargs):
        if "--record" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        is_local = cmd[0] == str(pt.LOCAL_LLM)
        question = cmd[4] if is_local else cmd[cmd.index("--system-prompt") + 1]
        if question == pt.ACTION_QUESTION:
            calls.append((cmd, input))
            calls.kwargs.append(kwargs)
            reply = reply_of(local if is_local else answer)
            assert reply is not None, f"the {'local model' if is_local else 'cloud model'} was asked, but this test gave it no reply"
        else:  # the similar-task check
            reply = {"answer": similar_answer}
        if reply.get("raises"):
            raise reply["raises"]
        out = reply.get("answer") or ""
        if not is_local:
            out = json.dumps({"result": out, "is_error": bool(reply.get("returncode"))})
        stderr = "ollama: connection refused\n" if is_local else "claude: not logged in\n"
        return type("R", (), {"returncode": reply.get("returncode", 0), "stdout": out, "stderr": stderr})()

    for var, value in (("PTODO_ACTION", action), ("PTODO_SIMILAR", similar)):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    return calls


PROBLEM = "perf: parallel verbs lose updates"  # no opener the free check knows, and no verb: the model's work


@pytest.mark.parametrize(
    "reply, problems",
    [
        ("1: PROBLEM\n2: ACTION\n3: PROBLEM", [1, 3]),
        ("1. problem\n2) Action", [1]),
        ("**1**: PROBLEM\n- 2: **ACTION**", [1]),
        ("Task 1 reads fine.\n1: ACTION\n2: ANSWER: PROBLEM", [2]),
        ("1: ACTION\n1: PROBLEM", [1]),  # the last line for a number counts
        ("1: PROBLEM\n9: PROBLEM", [1]),  # a number the tasks do not have is no answer
        ("2: PROBLEM", [2]),  # a task the reply leaves out is not flagged
    ],
)
def test_read_action_answers_takes_the_problems_a_reply_names(pt, reply, problems):
    assert pt.read_action_answers(reply, 3) == problems


@pytest.mark.parametrize("reply", ["", "all fine", "1 is a problem", "9: PROBLEM", "ANSWER: NONE"])
def test_read_action_answers_refuses_a_reply_that_answers_no_task(pt, reply):
    with pytest.raises(pt.ModelCannotAnswer, match="gave no `<number>: ACTION or PROBLEM` line"):
        pt.read_action_answers(reply, 3)


def test_add_asks_the_local_model_then_haiku_and_warns_about_a_headline_that_reads_as_a_problem(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: PROBLEM")
    code, out, err = run(pt, monkeypatch, capsys, "add", PROBLEM)
    assert code == 0 and out == f"added to Backlog: {PROBLEM}\n"  # stdout is what callers read, and the task is as written
    assert f"- [ ] {PROBLEM}\n" in path.read_text()
    assert [cmd[0] == str(pt.LOCAL_LLM) for cmd, _ in calls] == [True, False]  # the local model first, Haiku after it
    (_, local_in), (cloud_cmd, cloud_in) = calls
    assert local_in == cloud_in == f"Tasks:\n1. {PROBLEM}"  # the new task alone: none of the list
    assert cloud_cmd[cloud_cmd.index("--system-prompt") + 1] == pt.ACTION_QUESTION
    assert [k["timeout"] for k in calls.kwargs] == [pt.ACTION_TIMEOUT] * 2
    assert err.index("action check: asking Haiku, so the new task text goes to Anthropic") < err.index("reads as a problem")
    assert "PTODO_ACTION=off skips it, =local keeps it here" in err
    assert f"the headline of `{PROBLEM}` reads as a problem, not as something to do. The task was added as written" in err
    assert "start with a verb" in err and "connection refused" not in err and "ADR-" not in err  # the local model's failure is no news


def test_add_asks_haiku_nothing_when_the_local_model_answers(pt, monkeypatch, capsys):
    calls = fake_action_model(pt, monkeypatch, local="1: ACTION", answer=None)
    write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "add", PROBLEM)
    assert (code, err) == (0, "") and len(calls) == 1 and calls[0][0][0] == str(pt.LOCAL_LLM)  # nothing left the Mac, so no notice
    fake_action_model(pt, monkeypatch, local="1: PROBLEM", answer=None)
    code, _, err = run(pt, monkeypatch, capsys, "add", "perf: lock-free writes lose updates")
    assert code == 0 and "reads as a problem" in err and "Anthropic" not in err


def test_add_says_nothing_but_the_haiku_notice_when_haiku_finds_an_action(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_action_model(pt, monkeypatch, answer="1: ACTION")
    code, _, err = run(pt, monkeypatch, capsys, "add", PROBLEM)
    assert code == 0 and err == "tn todo: action check: asking Haiku, so the new task text goes to Anthropic (PTODO_ACTION=off skips it, =local keeps it here)\n"


@pytest.mark.parametrize(
    "answer, why",
    [
        ({"returncode": 1}, "Haiku claude -p failed: "),
        ("all fine", "Haiku gave no `<number>: ACTION or PROBLEM` line (it ended with 'all fine')"),
        ({"raises": subprocess.TimeoutExpired("claude", 20)}, "Haiku did not answer within 20 s"),
        ({"raises": FileNotFoundError(2, "No such file or directory")}, "Haiku cannot run claude: No such file or directory"),
    ],
)
def test_add_adds_the_task_and_says_why_when_no_judge_answers(pt, monkeypatch, capsys, answer, why):
    path = write_todo(pt)
    fake_action_model(pt, monkeypatch, answer=answer)
    code, out, err = run(pt, monkeypatch, capsys, "add", PROBLEM)
    assert code == 0 and out == f"added to Backlog: {PROBLEM}\n" and f"- [ ] {PROBLEM}\n" in path.read_text()
    assert "action check skipped: local model ollama: connection refused; " + why in err and "reads as a problem" not in err


@pytest.mark.parametrize(
    "action, similar, asked",
    [
        ("off", None, []),
        ("OFF", "local", []),  # PTODO_ACTION wins over PTODO_SIMILAR
        (None, "off", []),  # unset, it follows PTODO_SIMILAR=off: no model at all
        ("local", None, ["local"]),
        (None, "local", ["local"]),  # ... and =local: nothing leaves the Mac
        ("auto", "off", ["local", "cloud"]),
        (None, None, ["local", "cloud"]),  # the default: the local model, then Haiku
        ("on", "local", ["local", "cloud"]),
    ],
)
def test_ptodo_action_picks_the_judges_and_ptodo_similar_is_what_it_follows(pt, monkeypatch, capsys, action, similar, asked):
    write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: ACTION", action=action, similar=similar)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--not-duplicate", PROBLEM)
    assert code == 0 and ["local" if cmd[0] == str(pt.LOCAL_LLM) else "cloud" for cmd, _ in calls] == asked
    assert ("asking Haiku" in err) == ("cloud" in asked)
    assert ("action check skipped" in err) == (asked == ["local"])  # the local model alone, and down


def test_add_in_a_private_list_sends_the_new_task_to_the_local_model_alone(pt, monkeypatch, capsys):
    """A `.noindex` project's tasks never go to Anthropic, the new task's text included."""
    private_list(pt)
    calls = fake_action_model(pt, monkeypatch, answer=None)
    code, _, err = run(pt, monkeypatch, capsys, "add", PROBLEM)
    assert code == 0 and [cmd[0] for cmd, _ in calls] == [str(pt.LOCAL_LLM)]
    assert f"action check skipped: local model ollama: connection refused; Haiku left out, since {pt.proj} is private (.noindex there)" in err
    assert "asking Haiku" not in err
    fake_action_model(pt, monkeypatch, local="1: PROBLEM", answer=None)  # a local model that answers is still used
    code, _, err = run(pt, monkeypatch, capsys, "add", "perf: lock-free writes lose updates")
    assert code == 0 and "reads as a problem" in err and "skipped" not in err


def test_add_keeps_a_task_for_a_private_project_off_haiku_too(pt, monkeypatch, capsys):
    root = routed_home(pt, monkeypatch, private=True)
    calls = fake_action_model(pt, monkeypatch, answer=None)
    code, _, err = run(pt, monkeypatch, capsys, "add", "music: passport renewal lapses unnoticed")
    assert code == 0 and [cmd[0] for cmd, _ in calls] == [str(pt.LOCAL_LLM)] and "Haiku left out, since" in err
    calls = fake_action_model(pt, monkeypatch, answer="1: PROBLEM")  # a project that is not private is asked as any
    (root / "Music" / ".noindex").unlink()
    code, _, err = run(pt, monkeypatch, capsys, "add", "music: visa renewal lapses unnoticed")
    assert code == 0 and len(calls) == 2 and "reads as a problem" in err


@pytest.mark.parametrize(
    "flags, text",
    [
        ([], "the picker draws a dot"),  # the free check warned already: nothing left to ask
        ([], "Evaluate: the picker idea: parallel verbs lose updates"),  # a verb label: the headline is its object
        ([], "area: 2026-12-15: deadline: the review is due"),  # a dated task is an event
        (["--no-limit"], PROBLEM),  # the user's own task moves as it is
        (["--inbox", "--no-limit"], PROBLEM),
    ],
)
def test_add_asks_no_model_about_what_it_has_no_use_asking(pt, monkeypatch, capsys, flags, text):
    write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: PROBLEM")
    code, _, err = run(pt, monkeypatch, capsys, "add", *flags, text)
    assert code == 0 and calls == [] and "asking Haiku" not in err and "reads as a problem" not in err


def test_add_asks_no_model_when_it_refuses_the_task(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: PROBLEM", similar=None, similar_answer="Closest: 1. write docs\nANSWER: 1")
    code, out, err = run(pt, monkeypatch, capsys, "add", "area: parallel docs writes lose updates")
    assert code == 1 and out == "" and "an open task already covers this" in err and path.read_text() == SAMPLE
    assert calls == []  # the task is not added, so nothing about it is asked again
    code, _, err = run(pt, monkeypatch, capsys, "add", "perf: " + long_text(pt.LINE_MAX))
    assert code == 1 and calls == [] and "characters" in err


def test_add_runs_the_action_check_after_the_similar_task_check_and_with_not_duplicate(pt, monkeypatch, capsys):
    write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: PROBLEM", similar=None)  # the similar-task check asks Haiku too
    code, _, err = run(pt, monkeypatch, capsys, "add", "area: parallel verbs lose updates")
    assert code == 0 and len(calls) == 2 and "similar-task check: asking Haiku" in err and "reads as a problem" in err
    calls.clear()
    code, _, err = run(pt, monkeypatch, capsys, "add", "--not-duplicate", "area: sequential verbs lose updates")
    assert code == 0 and len(calls) == 2 and "similar-task check" not in err and "reads as a problem" in err


def test_add_sorted_asks_one_question_for_the_tasks_the_free_check_let_through(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_action_model(pt, monkeypatch, answer="1: ACTION\n2: PROBLEM")
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", "a: fix the picker", PROBLEM, "c: the picker draws a dot")
    assert code == 0 and out.count("added to Backlog") == 3 and PROBLEM in path.read_text()
    (_, local_sent), (_, sent) = calls  # one question, asked of the local model and then of Haiku; the task the free check flagged is not in it
    assert local_sent == sent == f"Tasks:\n1. a: fix the picker\n2. {PROBLEM}"
    assert err.count("reads as a problem") == 1 and f"`{PROBLEM}` reads as a problem" in err and "starts with `the`" in err


def test_add_cuts_a_long_headline_in_the_action_warning_and_asks_for_inbox_and_current_too(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_action_model(pt, monkeypatch, answer="1: PROBLEM")
    text = "perf: parallel verbs lose updates " + "x" * 30
    code, out, err = run(pt, monkeypatch, capsys, "add", "--inbox", "--current", text)
    assert code == 0 and "queued in todo.d/ for Current" in out and f"`{text[:60]}…` reads as a problem" in err
    (f,) = pt.inbox_files(path)
    assert f.read_text() == f"# Current\n\n- [ ] {text}\n"


def test_only_add_has_the_limit_long_tasks_from_elsewhere_are_kept(pt, monkeypatch, capsys):
    """Tasks the user wrote in nvim, or that a tool queued in todo.d/, may be long; nothing shortens them."""
    path = write_todo(pt, SAMPLE.replace("- [ ] write docs", "- [ ] " + long_text(400)))
    inbox_file(pt, "x.md", f"- [ ] {long_text(300)}\n")
    assert run(pt, monkeypatch, capsys, "import")[0] == 0
    assert run(pt, monkeypatch, capsys, "fmt")[0] == 0
    assert long_text(400) in path.read_text() and long_text(300) in path.read_text()


def test_queueing_the_same_task_again_replaces_its_file(pt, monkeypatch, capsys):
    path = write_todo(pt)
    for _ in range(2):  # --no-limit is how t.delegate queues a task the user wrote: the similar-task check does not apply
        run(pt, monkeypatch, capsys, "add", "--inbox", "--no-limit", "same")
    assert len(pt.inbox_files(path)) == 1
    run(pt, monkeypatch, capsys, "add", "--inbox", "--no-limit", "--current", "same")
    assert len(pt.inbox_files(path)) == 2  # another section is another file; the merge adds the text once


# ---- add: refuse a task an open one already covers


class Calls(list):
    """The (command, stdin) of every model call, in order; `.kwargs` holds each call's keyword arguments."""

    def __init__(self):
        super().__init__()
        self.kwargs = []


def fake_model(pt, monkeypatch, answer=None, returncode=0, raises=None, raw=None, local=None, mode=None):
    """Stand in for the judges of `add`'s similar-task check, told apart by the command. `claude -p` (Haiku, the default
    judge since 2026-12-03) replies with `answer`/`returncode` as the JSON `--output-format json` gives, with `raw` as stdout
    that is not that JSON, or raises `raises`. `local_llm ask` replies as `local` says (a dict of the same `answer`,
    `returncode` and `raises`) and fails the test when it is asked and `local` is None. `mode` is PTODO_SIMILAR; None leaves
    it unset, the real default. Returns the calls (command and stdin) it was sent."""
    calls = Calls()
    cloud = {"answer": answer, "returncode": returncode, "raises": raises}

    def fake_run(cmd, input=None, **kwargs):
        calls.append((cmd, input))
        calls.kwargs.append(kwargs)
        is_local = cmd[0] == str(pt.LOCAL_LLM)
        reply = local if is_local else cloud
        assert reply is not None, "the local model was asked, but this test gave it no reply (`local=`)"
        if is_local:  # local_llm is online by default: only an explicit --backend local keeps the tasks on the Mac
            assert cmd[1:4] == ["ask", "--backend", "local"], cmd
        if reply.get("raises"):
            raise reply["raises"]
        out = reply.get("answer") or ""
        if not is_local:  # `raw` is stdout that is not the JSON `--output-format json` gives
            out = raw if raw is not None else json.dumps({"result": out, "is_error": bool(reply.get("returncode"))})
        stderr = "ollama: connection refused\n" if is_local else "claude: not logged in\n"
        return type("R", (), {"returncode": reply.get("returncode", 0), "stdout": out, "stderr": stderr})()

    if mode is None:  # the `pt` fixture turns the check off; a test of the check asks for the default
        monkeypatch.delenv("PTODO_SIMILAR", raising=False)
    else:
        monkeypatch.setenv("PTODO_SIMILAR", mode)
    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    return calls


def test_add_refuses_a_task_the_model_says_an_open_one_covers(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, "Goal: write the docs.\nClosest: 1. write docs\nANSWER: 1")
    code, out, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 1 and out == ""
    assert "an open task already covers this" in err and "  - write docs\n" in err and "--not-duplicate" in err
    assert path.read_text() == SAMPLE
    ((cmd, content),) = calls  # one model call (Haiku), with the numbered open tasks (the finished ones left out) and the new text
    assert cmd[1:2] == ["-p"] and cmd[0] != str(pt.LOCAL_LLM)
    assert "NEW task:\ndocument the thing" in content and "1. write docs" in content
    assert "shipped thing" not in content and "abandoned" not in content


def test_a_repeat_with_a_step_added_is_refused_and_told_to_add_the_step_alone(pt, monkeypatch, capsys):
    """The question counts the open task's work plus one more step as a repeat (ADR-018, amended 2026-12-07): the refusal
    keeps its first words, which callers match ("not added"), and says the step goes in as a task of its own."""
    path = write_todo(pt)
    fake_model(pt, monkeypatch, "Actions: write the docs, then publish them.\nClosest: 1. write docs\nANSWER: 1")
    code, out, err = run(pt, monkeypatch, capsys, "add", "area: write the docs and publish them")
    assert code == 1 and path.read_text() == SAMPLE
    assert "\ntn todo: not added: an open task already covers this:\n  - write docs\n" in err  # after the Haiku notice
    assert "A step yours adds to it is a task of its own: add that step alone" in err
    assert "step" in pt.SIMILAR_QUESTION and "'after X'" in pt.SIMILAR_QUESTION  # a follow-up stays out of the repeats


def test_add_adds_the_task_when_the_model_answers_none_and_says_the_tasks_went_to_anthropic(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_model(pt, monkeypatch, "Goal: a different thing.\nANSWER: NONE")
    code, out, err = run(pt, monkeypatch, capsys, "add", "something else")
    assert code == 0 and "something else" in path.read_text()
    assert "similar-task check: asking Haiku, so the open tasks go to Anthropic" in err and "skipped" not in err


def test_add_takes_the_last_answer_line_when_the_steps_quote_the_format(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_model(pt, monkeypatch, "Reply with ANSWER: 1 only if equal.\nGoal: x.\nANSWER: NONE")
    assert run(pt, monkeypatch, capsys, "add", "something else")[0] == 0 and "something else" in path.read_text()


HAIKU_CANNOT = [
    pytest.param({"answer": "ANSWER: soon"}, "no `ANSWER:", id="no-answer-line"),
    pytest.param({"answer": "I think it is task 2."}, "no `ANSWER:", id="prose"),
    pytest.param({"answer": "ANSWER: 99"}, "no `ANSWER:", id="number-out-of-range"),
    pytest.param({"answer": ""}, "no `ANSWER:", id="empty"),
    pytest.param({"answer": "Closest: 2. write docs\nANSWER: 2"}, "did not copy that task's text", id="number-without-copy"),
    pytest.param({"answer": "Not logged in", "returncode": 1}, "claude -p failed: Not logged in", id="is-error"),
    pytest.param({"raw": "ANSWER: 1"}, "claude -p failed: claude: not logged in", id="not-json"),  # falls back to stderr
    pytest.param({"raises": subprocess.TimeoutExpired("claude", 60)}, "did not answer within 60 s", id="slow"),
    pytest.param({"raises": FileNotFoundError(2, "No such file or directory")}, "cannot run claude", id="no-claude"),
]


@pytest.mark.parametrize("haiku, why", HAIKU_CANNOT)
def test_add_goes_ahead_and_says_so_when_haiku_cannot_answer(pt, monkeypatch, capsys, haiku, why):
    """The check is a convenience, never a gate: a model that is out, slow or unclear adds the task as before."""
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, **haiku)
    code, out, err = run(pt, monkeypatch, capsys, "add", "new work")
    assert code == 0 and "new work" in path.read_text() and len(calls) == 1
    assert "similar-task check skipped: Haiku " in err and why in err


def test_add_refuses_the_same_words_without_asking_the_model(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    code, _, err = run(pt, monkeypatch, capsys, "add", "  Write   DOCS ")  # case and spacing do not make a new task
    assert code == 1 and "write docs" in err and calls == [] and path.read_text() == SAMPLE


def test_add_not_duplicate_skips_the_check_and_no_limit_does_too(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 2")
    assert run(pt, monkeypatch, capsys, "add", "--not-duplicate", "document the thing")[0] == 0
    assert run(pt, monkeypatch, capsys, "add", "--no-limit", "write docs")[0] == 0  # t.delegate: the user's own task
    assert calls == [] and "document the thing" in path.read_text()


def test_ptodo_similar_off_skips_the_model_but_not_the_same_words(pt, monkeypatch, capsys):
    write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 2", local={"answer": "ANSWER: 2"}, mode="off")  # neither Haiku nor the local model
    assert run(pt, monkeypatch, capsys, "add", "document the thing")[0] == 0 and calls == []
    assert run(pt, monkeypatch, capsys, "add", "write docs")[0] == 1


def test_add_inbox_and_current_are_checked_too(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_model(pt, monkeypatch, "Closest: 1. write docs\nANSWER: 1")
    for flags in (["--inbox"], ["--current"], ["--inbox", "--current"]):
        assert run(pt, monkeypatch, capsys, "add", *flags, "document the thing")[0] == 1
    assert not (pt.proj / "todo.d").exists()


def test_the_number_counts_only_when_the_model_copied_that_tasks_text(pt, monkeypatch, capsys):
    """Probe 2026-11-27: it named the neighbour's number while it copied the right task; a refusal naming an unrelated task is worse than none."""
    path = write_todo(pt)
    fake_model(pt, monkeypatch, "Goal: docs.\nClosest: 2. write docs\nANSWER: 2")  # candidate 2 is `fix bug PROJ-12!!: in parser`
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 0 and "document the thing" in path.read_text()
    assert "similar-task check skipped" in err and "answered 2 but did not copy that task's text" in err


def test_finished_tasks_are_not_compared_but_blocked_and_waiting_ones_are(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [x] done thing\n- [f] dropped thing\n- [b] stuck thing\n\n# Backlog\n")
    inbox_file(pt, "x.md", "# Backlog\n\n- [ ] queued thing\n")
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    assert run(pt, monkeypatch, capsys, "add", "fresh work")[0] == 0
    (_, content), = calls
    assert "stuck thing" in content and "queued thing" in content
    assert "done thing" not in content and "dropped thing" not in content
    assert run(pt, monkeypatch, capsys, "add", "Done Thing")[0] == 0  # the same words as a finished task: new work
    assert "- [ ] Done Thing" in path.read_text()


def test_add_to_an_empty_list_never_calls_the_model(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n# Backlog\n")
    calls = fake_model(pt, monkeypatch, "ANSWER: 1")
    assert run(pt, monkeypatch, capsys, "add", "first task")[0] == 0 and calls == []


def test_a_list_too_long_for_the_model_skips_it_with_a_note(pt, monkeypatch, capsys):
    write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 2", local={"answer": "ANSWER: 2"}, mode="auto")  # the cap holds for both judges
    monkeypatch.setattr(pt, "SIMILAR_MAX_CHARS", 10)
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 0 and calls == [] and "similar-task check skipped" in err and "over 10" in err


# ---- add: Haiku is the judge by default, the local model only on request (TodoNauta ADR-018, amended 2026-12-03)


@pytest.mark.parametrize("mode", [None, "on", "ON", "anything-else"])
def test_by_default_only_haiku_is_asked_and_the_local_model_is_never_run(pt, monkeypatch, capsys, mode):
    """The local model is off by default: unset, `on` or any other value asks Haiku, and `local=None` fails the test if `local_llm` runs."""
    write_todo(pt)
    calls = fake_model(pt, monkeypatch, "Goal: docs.\nClosest: 1. write docs\nANSWER: 1", mode=mode)
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 1 and "  - write docs\n" in err
    assert [c[0][0] == str(pt.LOCAL_LLM) for c in calls] == [False]  # one call, and not to the local model


LOCAL_CANNOT = [
    pytest.param({"raises": FileNotFoundError(2, "No such file or directory")}, "cannot run", id="missing"),
    pytest.param({"returncode": 1}, "connection refused", id="ollama-down"),
    pytest.param({"raises": subprocess.TimeoutExpired("local_llm", 90)}, "did not answer within 90 s", id="slow"),
    pytest.param({"answer": "I think it is task 1."}, "no `ANSWER:", id="no-answer-line"),
    pytest.param({"answer": "Closest: 2. write docs\nANSWER: 2"}, "did not copy that task's text", id="number-without-copy"),
]


@pytest.mark.parametrize("local, why", LOCAL_CANNOT)
def test_auto_asks_haiku_when_the_local_model_cannot_answer(pt, monkeypatch, capsys, local, why):
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, "Goal: write the docs.\nClosest: 1. write docs\nANSWER: 1", local=local, mode="auto")
    code, out, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 1 and out == "" and path.read_text() == SAMPLE
    assert "  - write docs\n" in err and "an open task already covers this" in err
    assert "asking Haiku, so the open tasks go to Anthropic" in err and why in err  # the line names why, and where the tasks go
    (local_cmd, local_in), (cloud_cmd, cloud_in) = calls  # the same open tasks went to both, the local model first
    assert local_cmd[0] == str(pt.LOCAL_LLM) and cloud_cmd[0] != str(pt.LOCAL_LLM) and local_in == cloud_in
    assert "NEW task:\ndocument the thing" in cloud_in and "1. write docs" in cloud_in and "shipped thing" not in cloud_in


@pytest.mark.parametrize("local_answer", ["Goal: x.\nANSWER: NONE", "Goal: x.\nClosest: 1. write docs\nANSWER: 1"])
def test_auto_does_not_ask_haiku_when_the_local_model_answered(pt, monkeypatch, capsys, local_answer):
    write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE", local={"answer": local_answer}, mode="auto")
    run(pt, monkeypatch, capsys, "add", "document the thing")
    assert len(calls) == 1 and calls[0][0][0] == str(pt.LOCAL_LLM)  # nothing left the Mac


@pytest.mark.parametrize("haiku, why", HAIKU_CANNOT)
def test_auto_names_both_reasons_when_neither_model_can_answer(pt, monkeypatch, capsys, haiku, why):
    """Still never a gate: with the local model and Haiku both out, the task is added and one line says why."""
    path = write_todo(pt)
    fake_model(pt, monkeypatch, local={"returncode": 1}, mode="auto", **haiku)
    code, out, err = run(pt, monkeypatch, capsys, "add", "new work")
    assert code == 0 and "new work" in path.read_text()
    assert "similar-task check skipped: local model ollama: connection refused; Haiku " in err and why in err


def test_ptodo_similar_local_asks_the_local_model_only_and_never_haiku(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 1", local={"returncode": 1}, mode="local")  # the open tasks stay on the Mac
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 0 and "document the thing" in path.read_text()
    assert [c[0][0] for c in calls] == [str(pt.LOCAL_LLM)] and "Haiku" not in err and "connection refused" in err


def test_ptodo_similar_local_can_refuse_a_task_with_the_local_answer(pt, monkeypatch, capsys):
    write_todo(pt)
    calls = fake_model(pt, monkeypatch, local={"answer": "Closest: 1. write docs\nANSWER: 1"}, mode="local")
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 1 and "  - write docs\n" in err and "Anthropic" not in err and len(calls) == 1


def test_the_haiku_call_is_isolated_like_ai_explains(pt, monkeypatch, capsys):
    """This script is itself a hook: a nested session that loaded hooks or ~/CLAUDE.md would run it again."""
    write_todo(pt)
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_DIRS", "/plugins")
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    run(pt, monkeypatch, capsys, "add", "document the thing")
    cmd = calls[0][0]
    assert cmd[1:2] == ["-p"] and "--safe-mode" in cmd and "--no-session-persistence" in cmd
    assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--model") + 1] == pt.CLOUD_MODEL == "haiku"
    assert cmd[cmd.index("--max-budget-usd") + 1] == pt.CLOUD_BUDGET_USD
    assert cmd[cmd.index("--system-prompt") + 1] == pt.SIMILAR_QUESTION  # the question is the system prompt, the tasks the message
    kwargs = calls.kwargs[0]
    assert kwargs["timeout"] == pt.CLOUD_TIMEOUT and "CLAUDE_CODE_PLUGIN_DIRS" not in kwargs["env"]
    assert not Path(kwargs["cwd"]).is_relative_to(Path.home())  # a directory under $HOME would walk up to ~/CLAUDE.md


def test_the_inbox_is_invisible_to_git(pt, monkeypatch, capsys):
    write_todo(pt)
    subprocess.run(["git", "init", "-q"], cwd=pt.proj, check=True)
    run(pt, monkeypatch, capsys, "add", "--inbox", "waiting")
    status = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=pt.proj, capture_output=True, text=True, check=True)
    assert "todo.d" not in status.stdout, status.stdout  # the auto-commit job runs `git add -A`


def test_import_merges_sections_and_order_oldest_first(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] a\n\n# Backlog\n\n- [ ] b\n")
    inbox_file(pt, "newer.md", "# Backlog\n\n- [ ] second\n", age=10)
    inbox_file(pt, "older.md", "- [ ] first\n", age=100)  # no heading: Backlog; 'older' sorts after 'newer' by name
    inbox_file(pt, "now.md", "# Current\n\n- [ ] urgent\n", age=1)
    code, out, _ = run(pt, monkeypatch, capsys, "import")
    assert code == 0 and "imported 3 task(s) from todo.d/" in out
    assert path.read_text() == "# Current\n\n- [ ] a\n- [ ] urgent\n\n# Backlog\n\n- [ ] b\n- [ ] first\n- [ ] second\n"
    assert pt.inbox_files(path) == []  # merged files are gone


def test_import_skips_a_text_already_open_or_queued_twice(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] a\n- [x] done one\n\n# Backlog\n")
    inbox_file(pt, "1.md", "# Backlog\n\n- [ ] a\n", age=40)  # open already
    inbox_file(pt, "2.md", "- [ ] done one\n", age=30)  # only a finished task has this text: new work
    inbox_file(pt, "3.md", "- [ ] twice\n", age=20)
    inbox_file(pt, "4.md", "# Current\n\n- [ ] twice\n", age=10)
    code, out, _ = run(pt, monkeypatch, capsys, "import")
    assert "imported 2 task(s)" in out
    assert path.read_text() == "# Current\n\n- [ ] a\n- [x] done one\n\n# Backlog\n\n- [ ] done one\n- [ ] twice\n"
    assert pt.inbox_files(path) == []  # the duplicates were consumed too


def test_a_failed_write_keeps_the_files(pt, monkeypatch):
    path = write_todo(pt)
    inbox_file(pt, "x.md", "- [ ] waiting\n")

    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(pt, "write_lines", boom)
    with pytest.raises(OSError):
        pt.import_inbox(path)
    assert len(pt.inbox_files(path)) == 1 and path.read_text() == SAMPLE


def test_a_crash_between_the_write_and_the_delete_merges_nothing_twice(pt, monkeypatch):
    path = write_todo(pt)
    inbox_file(pt, "x.md", "- [ ] waiting\n")
    real = pt.drop_files
    monkeypatch.setattr(pt, "drop_files", lambda files: None)  # the process dies right after the write
    assert pt.import_inbox(path) == 1
    merged = path.read_text()
    monkeypatch.setattr(pt, "drop_files", real)
    assert pt.import_inbox(path) == 0  # the text is open now: nothing added, the file is cleaned up
    assert path.read_text() == merged and pt.inbox_files(path) == []


def test_files_without_a_task_stay_and_half_written_ones_are_never_read(pt, monkeypatch, capsys):
    path = write_todo(pt)
    inbox_file(pt, "words.md", "just words\n")
    inbox_file(pt, "binary.md", b"\xff\xfe\x00")
    inbox_file(pt, "half.md.tmp", "- [ ] half written\n")
    code, out, err = run(pt, monkeypatch, capsys, "import")
    assert code == 0 and "nothing to import" in out and "2 file(s)" in err
    assert path.read_text() == SAMPLE
    assert sorted(f.name for f in pt.inbox_files(path)) == ["binary.md", "words.md"]
    assert (pt.proj / "todo.d" / "half.md.tmp").exists()


def test_a_change_merges_the_inbox_first(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n# Backlog\n\n- [ ] a\n")
    inbox_file(pt, "x.md", "- [ ] waiting\n")
    code, out, _ = run(pt, monkeypatch, capsys, "add", "mine")
    assert code == 0 and "imported 1 task(s) from todo.d/" in out and "added to Backlog: mine" in out
    assert tasks_in(path.read_text()) == ["- [ ] a", "- [ ] waiting", "- [ ] mine"]


def test_a_number_is_refused_once_the_merge_moved_the_numbers(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] a\n- [ ] b\n\n# Backlog\n\n- [ ] c\n")
    inbox_file(pt, "x.md", "# Current\n\n- [ ] new\n")  # lands before c: c is 4 now, not 3
    code, out, err = run(pt, monkeypatch, capsys, "done", "3")
    assert code == 1 and "imported 1 task(s)" in err and "numbers moved" in err
    assert tasks_in(path.read_text()) == ["- [ ] a", "- [ ] b", "- [ ] new", "- [ ] c"]  # merged, and nothing marked done
    assert pt.inbox_files(path) == []
    assert run(pt, monkeypatch, capsys, "done", "4")[0] == 0  # asked again with the numbers as they are


def test_start_without_a_selector_is_refused_once_the_merge_changed_the_first_new_task(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [x] a\n\n# Backlog\n\n- [ ] c\n")
    inbox_file(pt, "x.md", "# Current\n\n- [ ] new\n")
    code, _, err = run(pt, monkeypatch, capsys, "start")
    assert code == 1 and "numbers moved" in err
    assert tasks_in(path.read_text()) == ["- [ ] new", "- [x] a", "- [ ] c"]  # open tasks go above the finished ones
    code, out, _ = run(pt, monkeypatch, capsys, "start")
    assert code == 0 and "started: new" in out


def test_a_text_selector_and_a_lone_in_progress_task_go_ahead_after_the_merge(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [-] doing\n- [ ] b\n\n# Backlog\n\n- [ ] c\n")
    inbox_file(pt, "x.md", "# Current\n\n- [ ] new\n")
    code, out, _ = run(pt, monkeypatch, capsys, "done", "c")
    assert code == 0 and "imported 1 task(s)" in out and "done: c" in out
    inbox_file(pt, "y.md", "# Current\n\n- [ ] newer\n")
    code, out, _ = run(pt, monkeypatch, capsys, "done")  # the one task in progress: not a place in the list
    assert code == 0 and "done: doing" in out and "- [ ] newer" in path.read_text()


def test_sort_merges_the_inbox_before_ranking(pt, monkeypatch, capsys):
    path = write_todo(pt, SORTABLE)
    inbox_file(pt, "x.md", "- [ ] 0 waiting\n")
    monkeypatch.setattr(pt, "human_sort", lambda limit, top: sorted)
    code, out, _ = run(pt, monkeypatch, capsys, "sort")
    assert code == 0 and "imported 1 task(s)" in out and "- [ ] 0 waiting" in path.read_text()


def test_the_head_and_the_hook_count_waiting_files_without_merging_them(pt, monkeypatch, capsys):
    path = write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    inbox_file(pt, "x.md", "- [ ] waiting\n")
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ refactor loader"))["hookSpecificOutput"]
    assert "+ 1 waiting in todo.d/ (tn todo import)" in out["additionalContext"]
    assert path.read_text() == SAMPLE and len(pt.inbox_files(path)) == 1  # a prompt hook never writes the list
    code, out, _ = run(pt, monkeypatch, capsys, "head")
    assert "+ 1 waiting in todo.d/ (tn todo import)" in out
    assert "waiting" not in pt.render_head(pt.parse(lines_of(SAMPLE)))  # nothing queued, nothing said


# ---- `Main:` tasks: `delegate` takes them to the personal list's inbox, Main being a project folder
# (the `send-main` command that did it apart is gone)

MAINS = """\
# Current

- [ ] Main: buy a router
- [-] Main: already started
- [ ] fix the parser

# Backlog

- [ ] Main!!: renew the passport
- [ ] main: lowercase names Main too
- [ ] Maintenance: not the label
- [x] Main: finished long ago
- [ ] later one
"""


def main_home(pt, monkeypatch, text="# Current\n\n# Backlog\n"):
    """The root project Main under the fake HOME, with its list, and Demo next to it as this list's own project."""
    monkeypatch.setenv("HOME", str(pt.HOME))  # t.delegate finds the projects through HOME at the time it is loaded
    folder = pt.main_list().parent
    folder.mkdir(parents=True, exist_ok=True)
    pt.main_list().write_text(text, encoding="utf-8")
    pt.proj = folder.parent / "Demo"
    pt.proj.mkdir(exist_ok=True)
    return folder


def main_inbox_files(pt):
    """Every fragment in the personal inbox (the `.gitignore` the folder carries aside)."""
    folder = pt.main_list().parent / "todo.d"
    return sorted(f for f in folder.glob("*") if f.is_file() and f.name != ".gitignore") if folder.is_dir() else []


def test_main_list_is_the_root_projects_under_home(pt):
    assert pt.main_list() == pt.HOME / "Documents" / "Projects" / "Main" / "TODO.md"


def test_delegate_queues_the_main_tasks_in_the_personal_lists_inbox_and_removes_them(pt, monkeypatch, capsys):
    main_home(pt, monkeypatch, "# Current\n\n- [ ] mine\n")
    path = write_todo(pt, MAINS)
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert (code, err) == (0, "")
    assert out.strip() == "delegated 3 task(s) to other projects: Main 3"
    # each keeps its section; the label goes, except with `!` (the priority the sort reads); the case of the label does not
    # matter, as for any project, so `main:` goes too
    bodies = sorted(f.read_text() for f in main_inbox_files(pt))
    assert bodies == [
        "# Backlog\n\n- [ ] Main!!: renew the passport\n",
        "# Backlog\n\n- [ ] lowercase names Main too\n",
        "# Current\n\n- [ ] buy a router\n",
    ]
    assert path.read_text() == (
        "# Current\n\n- [-] Main: already started\n- [ ] fix the parser\n\n"
        "# Backlog\n\n- [ ] Maintenance: not the label\n- [x] Main: finished long ago\n- [ ] later one\n"
    )
    assert pt.main_list().read_text() == "# Current\n\n- [ ] mine\n"  # only its inbox grew
    assert not (pt.HOME / "Documents" / "notes").exists()  # the old personal list's folder is never the target


def test_delegate_in_the_personal_list_itself_leaves_its_main_tasks(pt, monkeypatch, capsys):
    """A `Main:` task in Main's own list is home already: delegate never sends a task to its own project."""
    folder = main_home(pt, monkeypatch, MAINS)
    for argv in (("delegate",), ("delegate", "--dry-run")):
        code, out, err = run(pt, monkeypatch, capsys, *argv, cwd=folder)
        assert (code, out.strip(), err) == (0, "nothing to delegate to other projects", "")
    assert pt.main_list().read_text() == MAINS and main_inbox_files(pt) == []


def test_a_crash_between_queueing_and_removing_loses_nothing(pt, monkeypatch, capsys):
    main_home(pt, monkeypatch)
    path = write_todo(pt, "# Current\n\n- [ ] Main: buy a router\n")
    monkeypatch.setattr(pt, "write_lines", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        run(pt, monkeypatch, capsys, "delegate")
    assert len(main_inbox_files(pt)) == 1 and "Main: buy a router" in path.read_text()  # in both places, not in none


def test_delegate_leaves_no_temp_file_behind_and_the_final_file_is_plain(pt, monkeypatch, capsys):
    folder = main_home(pt, monkeypatch)
    write_todo(pt, "# Current\n\n- [ ] Main: buy a router\n")
    run(pt, monkeypatch, capsys, "delegate")
    inbox = folder / "todo.d"
    assert sorted(f.name for f in inbox.iterdir()) == [".gitignore"] + [f.name for f in main_inbox_files(pt)]  # no temp left
    (f,) = main_inbox_files(pt)
    assert f.name.startswith("current-") and f.suffix == ".md"  # the shape `import` reads


def test_the_temp_file_is_not_an_md_file_so_a_merge_never_reads_it_half_written(pt, monkeypatch):
    """`s.todo import` reads `*.md` in a todo.d: while the fragment is written, no such file is there yet."""
    main_home(pt, monkeypatch)
    seen = []
    real_replace = pt.Path.replace

    def spy(self, target):
        assert self.exists()
        seen.append([p.name for p in self.parent.glob("*.md")])
        return real_replace(self, target)

    monkeypatch.setattr(pt.Path, "replace", spy)
    pt.drop_in_inbox(pt.main_list(), "buy a router")
    assert seen == [[]]


def test_the_real_script_carries_a_task_to_the_personal_list_and_import_merges_it(tmp_path):
    """End to end in a fake HOME: `s.todo delegate` from a project, then the `s.todo import` Main's ,mtt runs."""
    home = tmp_path / "home"
    proj = home / "Documents" / "Projects" / "Demo"
    main = home / "Documents" / "Projects" / "Main"
    proj.mkdir(parents=True)
    main.mkdir(parents=True)
    (proj / "TODO.md").write_text("# Current\n\n- [ ] Main: buy a router\n- [ ] work\n\n# Backlog\n\n- [ ] Main: renew the passport\n", encoding="utf-8")
    (main / "TODO.md").write_text("# Current\n\n- [ ] mine\n\n# Backlog\n\n- [ ] later\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(home)}
    gone = subprocess.run([*TN_TODO, "send-main"], cwd=proj, env=env, capture_output=True, text=True)
    assert gone.returncode == 2 and "invalid choice: 'send-main'" in gone.stderr  # retired: delegate does it
    sent = subprocess.run([*TN_TODO, "delegate"], cwd=proj, env=env, capture_output=True, text=True)
    assert sent.returncode == 0 and sent.stdout.strip() == "delegated 2 task(s) to other projects: Main 2", sent.stderr
    assert (proj / "TODO.md").read_text() == "# Current\n\n- [ ] work\n\n# Backlog\n"
    assert not (home / "Documents" / "notes").exists()  # nothing reaches the old personal list's folder
    assert (main / "TODO.md").read_text() == "# Current\n\n- [ ] mine\n\n# Backlog\n\n- [ ] later\n"  # delegate never writes the list
    pulled = subprocess.run([*TN_TODO, "import"], cwd=main, env=env, capture_output=True, text=True)
    assert pulled.returncode == 0, pulled.stderr
    assert (main / "TODO.md").read_text() == (
        "# Current\n\n- [ ] mine\n- [ ] buy a router\n\n# Backlog\n\n- [ ] later\n- [ ] renew the passport\n"
    )
    assert [f.name for f in (main / "todo.d").glob("*.md")] == []  # the importer consumed the fragments


# ---- delegate: tasks that name another project go to that project's inbox (nvim's ,mtt on a project list)

DELEGATES = """\
# Current

- [ ] Music: pay the tax
- [ ] music: lowercase names it too
- [ ] Music: renew the card+
- [-] Music: already started
- [ ] Demo: this project's own label stays
- [ ] fix the parser

# Backlog

- [ ] Music!!: renew the passport
- [ ] Bare: a folder with no TODO.md gets one
- [ ] nvim: ,mtt: a label that names no project
- [x] Music: finished long ago
- [ ] later one

# Fri 27 Nov 2026 10:00:00 GMT

- [ ] Music: in a dated section
"""


def delegation_home(pt, monkeypatch):
    """Projects under the fake HOME's Documents/Projects: Demo (this list's own), Music, Claude (with TODO.md), Bare (without)."""
    monkeypatch.setenv("HOME", str(pt.HOME))  # t.delegate finds the projects through HOME at the time it is loaded
    root = pt.HOME / "Documents" / "Projects"
    for name in ("Demo", "Music", "Claude"):
        (root / name).mkdir(parents=True)
        (root / name / "TODO.md").write_text("# Current\n\n# Backlog\n", encoding="utf-8")
    (root / "Bare").mkdir()
    pt.proj = root / "Demo"
    return root


def inbox_of(root, name):
    """{file name: text} of the visible files in a project's todo.d/."""
    folder = root / name / "todo.d"
    return {f.name: f.read_text() for f in sorted(folder.glob("*.md"))} if folder.is_dir() else {}


def test_delegate_queues_each_task_in_its_projects_inbox_and_removes_it(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    path = write_todo(pt, DELEGATES)
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and err == ""
    assert out.strip() == "delegated 4 task(s) to other projects: Music 3, Bare 1 (created TODO.md in Bare)"
    # the label goes, except with `!` (sorter ranks by that count); Current stays Current, the rest is Backlog
    assert sorted(inbox_of(root, "Music").values()) == [
        "# Backlog\n\n- [ ] Music!!: renew the passport\n",
        "# Current\n\n- [ ] lowercase names it too\n",
        "# Current\n\n- [ ] pay the tax\n",
    ]
    # Bare had no TODO.md: it got an empty one (ADR-009) and the task waits in its inbox like the others
    assert (root / "Bare" / "TODO.md").read_text() == "# Current\n\n# Backlog\n"
    assert list(inbox_of(root, "Bare").values()) == ["# Backlog\n\n- [ ] a folder with no TODO.md gets one\n"]
    assert path.read_text() == (
        "# Current\n\n- [ ] Music: renew the card+\n- [-] Music: already started\n"
        "- [ ] Demo: this project's own label stays\n- [ ] fix the parser\n\n"
        "# Backlog\n\n- [ ] nvim: ,mtt: a label that names no project\n"
        "- [x] Music: finished long ago\n- [ ] later one\n\n"
        "# Fri 27 Nov 2026 10:00:00 GMT\n\n- [ ] Music: in a dated section\n"
    )


def test_delegate_never_writes_the_other_projects_list(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    write_todo(pt, DELEGATES)
    before = (root / "Music" / "TODO.md").read_bytes()
    run(pt, monkeypatch, capsys, "delegate")
    assert (root / "Music" / "TODO.md").read_bytes() == before


def test_delegate_leaves_the_projects_own_label_and_names_it_by_the_folder_not_the_name(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    (root / "Alias").symlink_to(root / "Demo")  # a second name for this very folder: a label that uses it is still this project's
    path = write_todo(pt, "# Current\n\n- [ ] Demo: x\n- [ ] demo: y\n- [ ] Alias: z\n")
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "nothing to delegate to other projects"
    assert path.read_text() == "# Current\n\n- [ ] Demo: x\n- [ ] demo: y\n- [ ] Alias: z\n"
    assert not (root / "Demo" / "todo.d").exists()


def test_delegate_task_already_open_in_the_project_is_only_removed_here(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    (root / "Music" / "TODO.md").write_text("# Current\n\n- [-] pay the tax\n\n# Backlog\n\n- [x] old one\n", encoding="utf-8")
    path = write_todo(pt, "# Current\n\n- [ ] Music: pay the tax\n- [ ] Music: old one\n")
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "delegated 2 task(s) to other projects: Music 2"
    assert path.read_text() == "# Current\n"
    assert list(inbox_of(root, "Music").values()) == ["# Current\n\n- [ ] old one\n"]  # a finished one does not count as open


def test_delegate_task_blocked_in_the_project_is_only_removed_here(pt, monkeypatch, capsys):
    """A [b] copy there is work still to do, as for t.delegate: no second copy is queued (a pin: this verb already counted it)."""
    root = delegation_home(pt, monkeypatch)
    (root / "Music" / "TODO.md").write_text("# Current\n\n- [b] pay the tax\n", encoding="utf-8")
    path = write_todo(pt, "# Current\n\n- [ ] Music: pay the tax\n")
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "delegated 1 task(s) to other projects: Music 1"
    assert path.read_text() == "# Current\n"
    assert inbox_of(root, "Music") == {}


def test_delegate_twice_adds_no_second_copy(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    path = write_todo(pt, "# Current\n\n- [ ] Music: pay the tax\n")
    run(pt, monkeypatch, capsys, "delegate")
    path.write_text("# Current\n\n- [ ] Music: pay the tax\n", encoding="utf-8")  # nvim's `u`, then ,mtt again
    run(pt, monkeypatch, capsys, "delegate")
    assert list(inbox_of(root, "Music").values()) == ["# Current\n\n- [ ] pay the tax\n"]


def test_delegate_moves_a_task_over_the_200_character_limit_word_for_word(pt, monkeypatch, capsys):
    # the limit is for what Claude adds (`add`); a task the user wrote must arrive as it is, as t.delegate does with --no-limit
    root = delegation_home(pt, monkeypatch)
    body = long_text(pt.LINE_MAX + 50)  # the queued line `- [ ] body` is already over the limit
    assert len(f"- [ ] {body}") > pt.LINE_MAX
    path = write_todo(pt, f"# Current\n\n- [ ] Music: {body}\n")
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and err == "" and out.strip() == "delegated 1 task(s) to other projects: Music 1"
    assert list(inbox_of(root, "Music").values()) == [f"# Current\n\n- [ ] {body}\n"]
    assert path.read_text() == "# Current\n"


def test_delegate_moves_an_exploratory_task_and_keeps_its_plus(pt, monkeypatch, capsys):
    """A task that ends in a lone `+` (ADR-017) is no recurring one: it goes to the project that explores it, as written."""
    root = delegation_home(pt, monkeypatch)
    path = write_todo(pt, "# Current\n\n- [ ] Music: explore the tax rules +\n- [ ] Music: renew the card+\n")
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and "delegated 1 task(s) to other projects: Music 1" in out
    assert path.read_text() == "# Current\n\n- [ ] Music: renew the card+\n"  # a glued `+` still stays
    assert list(inbox_of(root, "Music").values()) == ["# Current\n\n- [ ] explore the tax rules +\n"]


MONEY_LIST = "# Current\n\n- [-] renew the passport\n- [x] pay the tax\n\n# Backlog\n\n- [b] close the old account\n"


def routed_home(pt, monkeypatch, private=False):
    """delegation_home with open, finished and waiting tasks in Music, and a task waiting in Bare (which has no list)."""
    root = delegation_home(pt, monkeypatch)
    (root / "Music" / "TODO.md").write_text(MONEY_LIST, encoding="utf-8")
    for name, task in (("Music", "queued in music"), ("Bare", "queued in bare")):
        (root / name / "todo.d").mkdir()
        (root / name / "todo.d" / "backlog-1.md").write_text(f"# Backlog\n\n- [ ] {task}\n", encoding="utf-8")
    (root / "Claude" / "TODO.md").write_text("# Current\n\n- [ ] claude's own work\n", encoding="utf-8")
    if private:
        (root / "Music" / ".noindex").write_text("", encoding="utf-8")
    write_todo(pt)
    return root


def test_add_compares_a_task_for_another_project_with_that_projects_list_too(pt, monkeypatch, capsys):
    """`Music: ...` lands in Music's list at `,mtt`: its open and waiting tasks are candidates, led by the
    label as the new task writes it; finished ones and the other projects' tasks are not."""
    routed_home(pt, monkeypatch)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    assert run(pt, monkeypatch, capsys, "add", "music: get a new passport")[0] == 0
    (_, content), = calls
    assert "write docs" in content  # this list's own check is untouched
    for task in ("music: renew the passport", "music: close the old account", "music: queued in music"):
        assert task in content
    assert "pay the tax" not in content and "claude's own work" not in content
    calls.clear()
    assert run(pt, monkeypatch, capsys, "add", "Bare: something for bare")[0] == 0
    assert "Bare: queued in bare" in calls[0][1]  # no TODO.md yet: what waits in its todo.d/ still counts


def test_add_refuses_the_same_words_as_another_projects_task_without_the_model(pt, monkeypatch, capsys):
    routed_home(pt, monkeypatch)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    code, _, err = run(pt, monkeypatch, capsys, "add", "--inbox", "Music: Renew  the PASSPORT")
    assert code == 1 and calls == [] and "Music: renew the passport" in err
    assert not (pt.proj / "todo.d").exists()


def test_add_compares_an_exploratory_task_for_another_project_with_that_projects_list_too(pt, monkeypatch, capsys):
    """A task that ends in a lone `+` (ADR-017) is no recurring one: `,mtt` moves it to Music, so Music's tasks are compared."""
    routed_home(pt, monkeypatch)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    assert run(pt, monkeypatch, capsys, "add", "music: explore the passport rules +")[0] == 0
    (_, content), = calls
    assert "music: renew the passport" in content and "music: queued in music" in content


def test_add_routes_no_task_of_its_own_project_a_recurring_one_or_an_unknown_label(pt, monkeypatch, capsys):
    routed_home(pt, monkeypatch)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    for text in ("Demo: the list's own label", "Music: water the plants+", "nvim: no project of that name"):
        assert run(pt, monkeypatch, capsys, "add", text)[0] == 0
    assert len(calls) == 3 and not any("passport" in content for _, content in calls)


def test_add_never_sends_a_private_projects_tasks_to_the_model(pt, monkeypatch, capsys):
    """A project with `.noindex` keeps its tasks off Anthropic, and a task bound for it never goes to Haiku either; the
    same words are still caught here."""
    root = routed_home(pt, monkeypatch, private=True)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    code, _, err = run(pt, monkeypatch, capsys, "add", "Music: get a new passport")
    assert code == 0 and calls == []
    assert f"the same words only, since {root / 'Music'} is private" in err
    assert run(pt, monkeypatch, capsys, "add", "Music: renew the passport")[0] == 1 and calls == []


def test_add_keeps_a_private_projects_tasks_off_the_local_model_too_but_not_this_lists(pt, monkeypatch, capsys):
    """PTODO_SIMILAR=local may ask the local model for a task bound for a private project: this list's tasks go, the
    private project's still do not (only a same-words match of them would)."""
    routed_home(pt, monkeypatch, private=True)
    calls = fake_model(pt, monkeypatch, local={"answer": "ANSWER: NONE"}, mode="local")
    assert run(pt, monkeypatch, capsys, "add", "Music: get a new passport")[0] == 0
    ((cmd, content),) = calls
    assert cmd[0] == str(pt.LOCAL_LLM) and "write docs" in content and "renew" not in content


def private_list(pt, where=None):
    """The sample list with a `.noindex` in `where` (default: the list's own folder)."""
    path = write_todo(pt)
    ((where or pt.proj) / pt.PRIVATE_MARKER).write_text("", encoding="utf-8")
    return path


@pytest.mark.parametrize("mode", [None, "on", "ON", "anything-else"])
def test_add_in_a_private_list_asks_no_haiku_and_says_so(pt, monkeypatch, capsys, mode):
    """A `.noindex` project's tasks never go to Anthropic, so the check is the same words alone."""
    path = private_list(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 1", mode=mode)  # Haiku would refuse it, were it asked
    code, out, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 0 and calls == [] and out == "added to Backlog: document the thing\n"
    assert f"the same words only, since {pt.proj} is private (.noindex there)" in err and "PTODO_SIMILAR=local" in err
    assert "Anthropic" in err and "asking Haiku" not in err
    assert "- [ ] document the thing" in path.read_text()


def test_add_in_a_private_list_still_refuses_the_same_words(pt, monkeypatch, capsys):
    path = private_list(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    code, _, err = run(pt, monkeypatch, capsys, "add", "--inbox", "Write  DOCS")
    assert code == 1 and calls == [] and "  - write docs\n" in err
    assert path.read_text() == SAMPLE and not (pt.proj / "todo.d").exists()


def test_add_in_a_private_list_queues_in_the_inbox_without_haiku(pt, monkeypatch, capsys):
    private_list(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 1")
    code, out, err = run(pt, monkeypatch, capsys, "add", "--inbox", "document the thing")
    assert code == 0 and calls == [] and out.startswith("queued in todo.d/") and "same words only" in err


def test_a_marker_above_the_list_makes_it_private_and_one_below_does_not(pt, monkeypatch, capsys):
    """The marker covers its folder and everything below it, as the local-model tool and the index read it."""
    private_list(pt, where=pt.HOME)  # the list is in HOME/proj
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    assert run(pt, monkeypatch, capsys, "add", "document the thing")[0] == 0 and calls == []
    (pt.HOME / pt.PRIVATE_MARKER).unlink()
    (pt.proj / "sub" / pt.PRIVATE_MARKER).write_text("", encoding="utf-8")  # a folder inside the project, not the list's
    assert run(pt, monkeypatch, capsys, "add", "document another thing")[0] == 0 and len(calls) == 1


def test_a_symlink_into_a_private_folder_is_private(pt, monkeypatch, capsys):
    secret = pt.HOME / "secret"
    secret.mkdir()
    (secret / pt.PRIVATE_MARKER).write_text("", encoding="utf-8")
    (secret / "TODO.md").write_text(SAMPLE, encoding="utf-8")
    link = pt.HOME / "link"
    link.symlink_to(secret)
    assert pt.private_folder(link / "TODO.md") == link  # the marker is in the folder the link names
    public = pt.HOME / "public"
    public.mkdir()
    (public / "TODO.md").symlink_to(secret / "TODO.md")  # a list in an unmarked folder that is a private list
    assert pt.private_folder(public / "TODO.md") == secret
    assert pt.private_folder(pt.proj / "TODO.md") is None


def test_a_private_list_may_still_ask_the_local_model(pt, monkeypatch, capsys):
    """=local keeps the tasks on the Mac, so it asks as it always did; =auto asks the local model and never falls to Haiku."""
    private_list(pt)
    calls = fake_model(pt, monkeypatch, "ANSWER: 1", local={"answer": "Closest: 1. write docs\nANSWER: 1"}, mode="local")
    assert run(pt, monkeypatch, capsys, "add", "document the thing")[0] == 1
    assert [cmd[0] for cmd, _ in calls] == [str(pt.LOCAL_LLM)]
    calls = fake_model(pt, monkeypatch, "Closest: 1. write docs\nANSWER: 1", local={"returncode": 1}, mode="auto")
    code, _, err = run(pt, monkeypatch, capsys, "add", "document the thing")
    assert code == 0 and [cmd[0] for cmd, _ in calls] == [str(pt.LOCAL_LLM)]  # the local model failed: no Haiku after it
    assert "similar-task check skipped: local model" in err and "Anthropic" not in err


def test_add_leaves_the_other_list_out_when_both_are_over_the_window(pt, monkeypatch, capsys):
    """The bigger listing never switches off the check this list already had."""
    routed_home(pt, monkeypatch)
    own = len(pt.listing_of(pt.similar_candidates(pt.proj / "TODO.md", pt.read_lines(pt.proj / "TODO.md"))))
    monkeypatch.setattr(pt, "SIMILAR_MAX_CHARS", own + 10)
    calls = fake_model(pt, monkeypatch, "ANSWER: NONE")
    code, _, err = run(pt, monkeypatch, capsys, "add", "Music: get a new passport")
    assert code == 0 and len(calls) == 1 and "write docs" in calls[0][1] and "renew" not in calls[0][1]
    assert "Music's open tasks left out" in err
    assert run(pt, monkeypatch, capsys, "add", "Music: renew the passport")[0] == 1  # the same words still count


def test_delegate_merges_the_waiting_inbox_first_so_a_queued_task_goes_too(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    write_todo(pt, "# Current\n\n- [ ] fix the parser\n")
    run(pt, monkeypatch, capsys, "add", "--inbox", "Music: queued by another session")
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0
    assert out.splitlines() == ["imported 1 task(s) from todo.d/", "delegated 1 task(s) to other projects: Music 1"]
    assert (pt.proj / "TODO.md").read_text() == "# Current\n\n- [ ] fix the parser\n\n# Backlog\n"  # the merge made the section
    assert list(inbox_of(root, "Music").values()) == ["# Backlog\n\n- [ ] queued by another session\n"]
    assert inbox_of(root, "Demo") == {}  # this project's inbox is consumed


def test_delegate_makes_the_list_once_for_a_project_that_has_none_and_says_so_on_the_first_line(pt, monkeypatch, capsys):
    """nvim's ,mtt shows only stdout's first line (`^delegated `) and treats stderr as a warning: the news goes in that line."""
    root = delegation_home(pt, monkeypatch)
    write_todo(pt, "# Current\n\n- [ ] Bare: one\n- [ ] Music: pay\n\n# Backlog\n\n- [ ] bare: two\n- [ ] Bare: three\n")
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and err == ""
    assert out.splitlines() == ["delegated 4 task(s) to other projects: Bare 3, Music 1 (created TODO.md in Bare)"]
    assert (root / "Bare" / "TODO.md").read_text() == "# Current\n\n# Backlog\n"
    assert len(inbox_of(root, "Bare")) == 3
    # the list exists now: another round makes nothing and its line has no news
    write_todo(pt, "# Backlog\n\n- [ ] Bare: four\n")
    assert run(pt, monkeypatch, capsys, "delegate")[1].strip() == "delegated 1 task(s) to other projects: Bare 1"


def test_delegate_never_overwrites_a_list_that_appeared_meanwhile(pt):
    """`new_list` creates exclusively: a list another session or nvim made between the check and the write stays as it is."""
    target = pt.HOME / "List" / "TODO.md"
    target.parent.mkdir(parents=True)
    assert pt.new_list(target) is True and target.read_text() == pt.TEMPLATE
    target.write_text("# Current\n\n- [ ] mine\n")
    assert pt.new_list(target) is False
    assert target.read_text() == "# Current\n\n- [ ] mine\n"


def test_delegate_that_cannot_make_the_list_keeps_the_task_and_still_moves_the_others(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    (root / "Bare").chmod(0o500)  # read-only: the empty list cannot be written there
    path = write_todo(pt, "# Current\n\n- [ ] Bare: a task\n- [ ] Music: pay the tax\n")
    try:
        code, out, err = run(pt, monkeypatch, capsys, "delegate")
    finally:
        (root / "Bare").chmod(0o700)
    assert code == 0 and out.strip() == "delegated 1 task(s) to other projects: Music 1"
    assert err.startswith("failed to queue 'Bare: a task' in Bare:")
    assert path.read_text() == "# Current\n\n- [ ] Bare: a task\n"
    assert not (root / "Bare" / "TODO.md").exists() and not (root / "Bare" / "todo.d").exists()


def test_init_here_makes_the_list_in_the_folder_not_at_the_git_root(pt, monkeypatch, capsys):
    """`delegate` needs this for a project folder that sits inside some other repository."""
    repo, sub = pt.HOME / "repo", pt.HOME / "repo" / "sub"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    code, out, _ = run(pt, monkeypatch, capsys, "init", "--here", cwd=sub)
    assert code == 0 and (sub / "TODO.md").read_text() == pt.TEMPLATE and not (repo / "TODO.md").exists()
    assert run(pt, monkeypatch, capsys, "init", "--here", cwd=sub)[0] == 1  # still refuses to overwrite
    code, *_ = run(pt, monkeypatch, capsys, "init", cwd=sub)  # without --here: at the git root, as before
    assert code == 0 and (repo / "TODO.md").read_text() == pt.TEMPLATE


def test_delegate_that_cannot_queue_keeps_that_task_and_still_moves_the_others(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    (root / "Claude" / "todo.d").write_text("not a folder")  # the inbox cannot be created
    path = write_todo(pt, "# Current\n\n- [ ] Claude: fix the hook\n- [ ] Music: pay the tax\n")
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "delegated 1 task(s) to other projects: Music 1"
    assert err.startswith("failed to queue 'Claude: fix the hook' in Claude:")
    assert path.read_text() == "# Current\n\n- [ ] Claude: fix the hook\n"


def test_delegate_to_a_project_list_that_cannot_be_read_keeps_the_task(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    (root / "Music" / "TODO.md").write_bytes(b"# Current\n\n- [ ] caf\xe9\n")  # not UTF-8
    path = write_todo(pt, "# Current\n\n- [ ] Music: pay the tax\n")
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "nothing to delegate to other projects"
    assert "failed to queue 'Music: pay the tax' in Music:" in err
    assert path.read_text() == "# Current\n\n- [ ] Music: pay the tax\n"
    assert inbox_of(root, "Music") == {}


def front_of(root, name, *lines):
    """Give a project's TODO.md a front matter block (ADR-003) with `lines`, keeping its empty list."""
    (root / name / "TODO.md").write_text("---\n" + "".join(f"{line}\n" for line in lines) + "---\n\n# Current\n\n# Backlog\n", encoding="utf-8")


def test_delegate_routes_a_label_that_is_an_alias_in_the_projects_front_matter(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    front_of(root, "Music", "project: Music", "aliases: MN, cash")
    path = write_todo(pt, "# Current\n\n- [ ] mn: pay the tax\n- [ ] CASH: count it\n- [ ] keep\n")
    code, out, err = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and err == "" and out.strip() == "delegated 2 task(s) to other projects: Music 2"
    assert sorted(inbox_of(root, "Music").values()) == ["# Current\n\n- [ ] count it\n", "# Current\n\n- [ ] pay the tax\n"]
    assert path.read_text() == "# Current\n\n- [ ] keep\n"


def test_delegate_leaves_a_task_that_uses_an_alias_of_the_lists_own_project(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    text = "---\nproject: Demo\naliases: dm\n---\n\n# Current\n\n- [ ] DM: x\n"
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "nothing to delegate to other projects"
    assert path.read_text() == text
    assert not (root / "Demo" / "todo.d").exists()


def test_delegate_keeps_a_task_whose_alias_two_projects_claim_and_the_dry_run_says_why(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    front_of(root, "Music", "aliases: tn")
    front_of(root, "Claude", "aliases: TN")
    text = "# Current\n\n- [ ] TN: which one\n- [ ] Music: fine\n"
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "delegate", "--dry-run")
    assert code == 0 and out.splitlines() == [
        "would delegate to Music: fine",
        "would leave in place (alias 'tn' is claimed by Claude and Music): TN: which one",
    ]
    assert run(pt, monkeypatch, capsys, "delegate")[1].strip() == "delegated 1 task(s) to other projects: Music 1"
    assert path.read_text() == "# Current\n\n- [ ] TN: which one\n"


# ---- an optional review before a task becomes [x]: a second agent tries to break the claim (TodoNauta ADR-027)

REVIEWED_LIST = "---\nproject: Demo\nreview: adversarial\n---\n\n" + SAMPLE


def in_session(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")  # what a Claude Code session's Bash call has, the user's own shell does not


def test_done_is_not_gated_by_default_even_in_a_session(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    write_todo(pt)
    code, out, err = run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert code == 0 and "done: refactor loader" in out and err == ""


def test_a_session_is_refused_a_done_when_the_list_asks_for_a_review_and_nothing_is_written(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    path = write_todo(pt, REVIEWED_LIST)
    code, out, err = run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert code == 1 and out == ""
    assert "not marked done yet: refactor loader" in err and "second agent" in err
    assert "Task: refactor loader" in err and "VERDICT: HOLDS" in err and "VERDICT: BROKEN" in err
    assert "--reviewed" in err and "never\n   run tn todo" in err
    assert path.read_text() == REVIEWED_LIST  # the task is still [-]


def test_the_review_brief_names_the_task_to_attack_not_a_conclusion(pt):
    brief = pt.review_brief("area: it's done")
    assert "Task: area: it's done" in brief and "Your job is to show it is not" in brief
    assert "Do not tell it what you concluded" in brief  # a reviewer handed the conclusion confirms it
    assert "Run the tests that cover it" in brief and "edit no file" in brief  # attack for real, but read only


def test_the_rerun_line_in_the_brief_gives_the_task_text_back_when_a_shell_reads_it(pt):
    text = "area: it's \"done\" $(now)"
    line = next(ln for ln in pt.review_brief(text).splitlines() if ln.startswith("3. HOLDS"))
    command = line.split("run `", 1)[1].split("` (single quotes", 1)[0]
    assert shlex.split(command) == ["tn", "todo", "done", "--reviewed", "<its VERDICT line>", text]


def test_the_brief_single_quotes_the_verdict_so_a_shell_expands_nothing_in_it(pt):
    brief = pt.review_brief("refactor loader")
    assert "--reviewed '<its VERDICT line>'" in brief and '--reviewed "' not in brief
    assert "no markdown, backticks, $ or quotes" in brief  # what the reviewer's last line must avoid


def test_a_user_outside_a_session_is_never_held_up_by_the_review(pt, monkeypatch, capsys):
    write_todo(pt, REVIEWED_LIST)
    code, out, err = run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert code == 0 and "done: refactor loader" in out and err == ""


def test_reviewed_marks_the_task_done_and_echoes_the_verdict_without_writing_it(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    path = write_todo(pt, REVIEWED_LIST)
    verdict = "VERDICT: HOLDS - ran the suite, read the diff,   tried an empty list"
    code, out, err = run(pt, monkeypatch, capsys, "done", "--reviewed", verdict, "refactor loader")
    assert code == 0 and err == ""
    assert "done: refactor loader (reviewed: VERDICT: HOLDS - ran the suite, read the diff, tried an empty list)" in out
    assert "Comb the list" in out  # the comb still follows
    assert "- [x] refactor loader" in path.read_text() and "HOLDS" not in path.read_text()  # a list holds no notes
    assert path.read_text().startswith("---\nproject: Demo\nreview: adversarial\n---\n\n# Current\n")  # the front matter is untouched


@pytest.mark.parametrize(
    "verdict",
    [
        "  ",
        "VERDICT: BROKEN - the empty list fails",
        "VERDICT: BROKEN - holds nothing",
        "all good",
        "NOT HOLDS",
        "BROKEN: HOLDS later",
        "`VERDICT: BROKEN - holds nothing`",
        "VERDICT: HOLDSX - a word that only starts like it",
    ],
)
def test_reviewed_refuses_no_verdict_and_any_verdict_that_does_not_start_with_holds(pt, monkeypatch, capsys, verdict):
    in_session(monkeypatch)
    path = write_todo(pt, REVIEWED_LIST)
    code, out, err = run(pt, monkeypatch, capsys, "done", "--reviewed", verdict, "refactor loader")
    assert code == 1 and out == "" and "VERDICT: HOLDS" in err and "the task stays" in err
    assert path.read_text() == REVIEWED_LIST  # a BROKEN task stays [-]


@pytest.mark.parametrize(
    "verdict",
    [
        "VERDICT: HOLDS - tried it",
        "verdict:   holds - tried it",
        "HOLDS",
        "Holds: nothing broke",
        "`VERDICT: HOLDS - tried it`",  # the brief shows the line in backticks and a reviewer may echo them
        "**VERDICT: HOLDS - tried it**",
        "- VERDICT: HOLDS - tried it",
        "> VERDICT: HOLDS - tried it",
    ],
)
def test_reviewed_takes_a_holds_verdict_however_it_is_cased_or_wrapped_in_markdown(pt, monkeypatch, capsys, verdict):
    in_session(monkeypatch)
    path = write_todo(pt, REVIEWED_LIST)
    code, _, _ = run(pt, monkeypatch, capsys, "done", "--reviewed", verdict, "refactor loader")
    assert code == 0 and "- [x] refactor loader" in path.read_text()


def test_the_review_gate_names_no_task_when_the_selector_matches_none(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    write_todo(pt, REVIEWED_LIST)
    code, out, err = run(pt, monkeypatch, capsys, "done", "no such task")
    assert code == 1 and "no open task matches" in err and "second agent" not in err


def test_the_gate_holds_for_a_task_the_comb_finishes_too(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    path = write_todo(pt, REVIEWED_LIST)
    code, _, err = run(pt, monkeypatch, capsys, "done", "write docs")  # not the session's own [-] task
    assert code == 1 and "Task: write docs" in err and "- [ ] write docs" in path.read_text()


@pytest.mark.parametrize("argv", [("drop", "later one"), ("moved", "later one", "--to", "Main"), ("start", "later one")])
def test_the_review_gate_leaves_the_other_status_commands_alone(pt, monkeypatch, capsys, argv):
    in_session(monkeypatch)
    write_todo(pt, REVIEWED_LIST)
    code, _, err = run(pt, monkeypatch, capsys, *argv)
    assert code == 0 and err == ""


@pytest.mark.parametrize(
    "value", ["adversarial", "Adversarial", '"adversarial"', "'adversarial'", "  adversarial  ", "on", "ON", "true", "yes", "1"]
)
def test_the_front_matter_key_turns_the_review_on_however_it_is_spelled(pt, monkeypatch, value):
    in_session(monkeypatch)
    assert pt.review_wanted(["---", f"review: {value}", "---", "", "# Current"])


@pytest.mark.parametrize(
    "lines",
    [
        ["# Current", "- [ ] review: adversarial"],  # a task, not the front matter
        ["---", "project: Demo", "---", "", "# Current", "- [ ] review: adversarial"],  # outside the block
        ["---", "review: off", "---"],
        ["---", "review: no", "---"],
        ["---", "review: 0", "---"],
        ["---", "Review: adversarial", "---"],  # the key is lower case
        ["---", "reviewer: adversarial", "---"],
        ["---", "review: adversarial"],  # a block that never closes is no front matter
        [],
    ],
)
def test_only_review_adversarial_in_the_front_matter_turns_the_review_on(pt, monkeypatch, lines):
    in_session(monkeypatch)
    assert not pt.review_wanted(lines)


def test_ptodo_review_overrides_the_list_either_way(pt, monkeypatch, capsys):
    in_session(monkeypatch)
    monkeypatch.setenv("PTODO_REVIEW", "on")
    assert pt.review_wanted(["# Current"])  # on, whatever the list says
    monkeypatch.setenv("PTODO_REVIEW", "off")
    path = write_todo(pt, REVIEWED_LIST)
    assert not pt.review_wanted(["---", "review: adversarial", "---"])
    code, out, _ = run(pt, monkeypatch, capsys, "done", "refactor loader")
    assert code == 0 and "- [x] refactor loader" in path.read_text()


@pytest.mark.parametrize("value", ["on", "ON", "true", "yes", "1"])
def test_ptodo_review_takes_the_same_on_spellings_as_the_front_matter(pt, monkeypatch, value):
    in_session(monkeypatch)
    monkeypatch.setenv("PTODO_REVIEW", value)
    assert pt.review_wanted(["# Current"])


def test_ptodo_review_with_an_unknown_value_leaves_the_list_in_charge(pt, monkeypatch):
    in_session(monkeypatch)
    monkeypatch.setenv("PTODO_REVIEW", "maybe")
    assert not pt.review_wanted(["# Current"])
    assert pt.review_wanted(["---", "review: adversarial", "---"])


def test_the_docs_say_how_the_review_is_turned_on_and_what_done_takes(pt, capsys):
    assert "Review (TodoNauta ADR-027)" in pt.__doc__ and "PTODO_REVIEW" in pt.__doc__  # the module docstring is the manual
    with pytest.raises(SystemExit):
        pt.main(["done", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "--reviewed VERDICT" in out and "when the list's review is on" in out


def test_a_list_keeps_its_front_matter_with_aliases_byte_for_byte_through_add_start_and_done(pt, monkeypatch, capsys):
    header = "---\nproject: Demo\naliases: TN, tn2\n---\n\n"
    path = write_todo(pt, header + "# Current\n\n- [ ] first\n\n# Backlog\n")
    run(pt, monkeypatch, capsys, "add", "--current", "area: second")
    run(pt, monkeypatch, capsys, "start", "area: second")
    run(pt, monkeypatch, capsys, "done", "area: second")
    run(pt, monkeypatch, capsys, "fmt")
    assert path.read_text().startswith(header + "# Current\n\n")
    assert "- [x] area: second" in path.read_text()


def test_delegate_with_nothing_to_delegate_changes_nothing(pt, monkeypatch, capsys):
    delegation_home(pt, monkeypatch)
    text = "# Current\n\n- [ ] fix the parser\n- [ ] nvim: ,mtt: x\n\n# Backlog\n\n- [ ] later one\n"
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "delegate")
    assert code == 0 and out.strip() == "nothing to delegate to other projects"
    assert path.read_text() == text


def test_delegate_dry_run_names_what_moves_and_what_stays_and_writes_nothing(pt, monkeypatch, capsys):
    root = delegation_home(pt, monkeypatch)
    path = write_todo(pt, DELEGATES)
    code, out, _ = run(pt, monkeypatch, capsys, "delegate", "--dry-run")
    assert code == 0
    assert out.splitlines() == [
        "would delegate to Music: pay the tax",
        "would delegate to Music: lowercase names it too",
        "would delegate to Music: Music!!: renew the passport",
        "would create TODO.md in Bare",
        "would delegate to Bare: a folder with no TODO.md gets one",
        "would leave in place (recurring): Music: renew the card+",
    ]
    assert path.read_text() == DELEGATES
    assert inbox_of(root, "Music") == {}
    assert not (root / "Bare" / "TODO.md").exists() and not (root / "Bare" / "todo.d").exists()  # a dry run writes nothing, lists included


def test_delegate_dry_run_with_nothing_says_so(pt, monkeypatch, capsys):
    delegation_home(pt, monkeypatch)
    write_todo(pt, "# Current\n\n- [ ] fix the parser\n")
    assert run(pt, monkeypatch, capsys, "delegate", "--dry-run")[1].strip() == "nothing to delegate to other projects"


def test_the_real_script_delegates_and_the_target_merges_it_with_its_own_command(tmp_path):
    """End to end in a fake HOME: s.todo delegate in one project, then s.todo import in the other (what its own ,mtt does)."""
    home = tmp_path / "home"
    root = home / "Documents" / "Projects"
    demo, music = root / "Demo", root / "Music"
    for folder in (demo, music):
        folder.mkdir(parents=True)
    (demo / "TODO.md").write_text("# Current\n\n- [ ] Music: pay the tax\n- [ ] work\n\n# Backlog\n\n- [ ] Music: later\n", encoding="utf-8")
    (music / "TODO.md").write_text("# Current\n\n- [ ] existing\n\n# Backlog\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(home)}
    sent = subprocess.run([*TN_TODO, "delegate"], cwd=demo, env=env, capture_output=True, text=True)
    assert sent.returncode == 0 and sent.stdout.strip() == "delegated 2 task(s) to other projects: Music 2", sent.stderr
    assert (demo / "TODO.md").read_text() == "# Current\n\n- [ ] work\n\n# Backlog\n"
    got = subprocess.run([*TN_TODO, "import"], cwd=music, env=env, capture_output=True, text=True)
    assert got.returncode == 0 and got.stdout.splitlines()[0] == "imported 2 task(s) from todo.d/", got.stderr
    assert (music / "TODO.md").read_text() == "# Current\n\n- [ ] existing\n- [ ] pay the tax\n\n# Backlog\n\n- [ ] later\n"


def test_the_real_script_delegates_to_a_project_with_no_list_and_makes_it(tmp_path):
    """End to end in a fake HOME, as nvim's ,mtt runs it: the target folder has no TODO.md (Hotel, before ADR-009)."""
    home = tmp_path / "home"
    root = home / "Documents" / "Projects"
    demo, hotel = root / "Demo", root / "Hotel"
    for folder in (demo, hotel):
        folder.mkdir(parents=True)
    (demo / "TODO.md").write_text("# Current\n\n- [ ] Hotel: hunt\n- [ ] work\n\n# Backlog\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(home)}

    dry = subprocess.run([*TN_TODO, "delegate", "--dry-run"], cwd=demo, env=env, capture_output=True, text=True)
    assert dry.stdout.splitlines() == ["would create TODO.md in Hotel", "would delegate to Hotel: hunt"], dry.stderr
    assert not (hotel / "TODO.md").exists() and not (hotel / "todo.d").exists()

    sent = subprocess.run([*TN_TODO, "delegate"], cwd=demo, env=env, capture_output=True, text=True)
    assert sent.returncode == 0 and sent.stderr == "", sent.stderr
    assert sent.stdout.splitlines() == ["delegated 1 task(s) to other projects: Hotel 1 (created TODO.md in Hotel)"]
    assert (demo / "TODO.md").read_text() == "# Current\n\n- [ ] work\n\n# Backlog\n"
    assert (hotel / "TODO.md").read_text() == "# Current\n\n# Backlog\n"
    got = subprocess.run([*TN_TODO, "import"], cwd=hotel, env=env, capture_output=True, text=True)
    assert got.returncode == 0 and got.stdout.splitlines()[0] == "imported 1 task(s) from todo.d/", got.stderr
    assert (hotel / "TODO.md").read_text() == "# Current\n\n- [ ] hunt\n\n# Backlog\n"


# ---- prune: the done and dropped tasks of Current and Backlog go (nvim's ,mtt, project lists)

PRUNABLE = """\
# Current

- [-] doing
- [ ] open one
- [x] shipped
- [f] dropped

# Backlog

- [ ] later one
- [x] done later
- [ ] later two

# Tue 24 Nov 2026 22:59:23 GMT

- [x] an old snapshot task
"""


def test_prune_removes_done_and_dropped_tasks(pt):
    lines = lines_of(PRUNABLE)
    gone = pt.do_prune(lines)
    assert [(t.status, t.text) for t in gone] == [("x", "shipped"), ("f", "dropped"), ("x", "done later")]
    assert lines == [
        "# Current", "", "- [-] doing", "- [ ] open one", "",
        "# Backlog", "", "- [ ] later one", "- [ ] later two", "",
        "# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] an old snapshot task",
    ]  # fmt: skip


def test_prune_leaves_the_dated_sections_alone(pt):
    lines = lines_of(PRUNABLE)
    pt.do_prune(lines)
    assert lines[-3:] == ["# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] an old snapshot task"]


def test_prune_with_nothing_done_changes_nothing(pt):
    text = "# Current\n\n- [-] doing\n- [ ] open\n\n# Backlog\n\n- [ ] later\n"
    lines = lines_of(text)
    assert pt.do_prune(lines) == [] and lines == lines_of(text)


def test_cli_prune_writes_the_list_and_names_what_went(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    code, out, _ = run(pt, monkeypatch, capsys, "prune")
    assert code == 0 and out.strip() == "pruned 3 done, dropped or moved task(s): shipped | dropped | done later"
    text = path.read_text()
    assert tasks_in(text) == ["- [-] doing", "- [ ] open one", "- [ ] later one", "- [ ] later two", "- [x] an old snapshot task"]


def test_cli_prune_with_nothing_to_remove_says_so_and_keeps_the_file_byte_identical(pt, monkeypatch, capsys):
    text = "# Current\n\n- [ ] open\n\n# Backlog\n\n- [ ] later\n"
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "prune")
    assert code == 0 and out.strip() == "nothing to prune" and path.read_text() == text


def test_cli_prune_merges_the_inbox_first_and_keeps_what_it_merged(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    inbox_file(pt, "q.md", "- [ ] queued from elsewhere\n")
    code, out, _ = run(pt, monkeypatch, capsys, "prune")
    assert code == 0 and "imported 1 task(s)" in out and "pruned 3" in out
    assert "- [ ] queued from elsewhere" in path.read_text() and pt.inbox_files(path) == []


def test_cli_prune_dry_run_names_the_tasks_and_writes_nothing(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    inbox_file(pt, "q.md", "- [ ] waiting in todo.d\n")  # a dry run does not merge either
    code, out, _ = run(pt, monkeypatch, capsys, "prune", "--dry-run")
    assert code == 0
    assert out.splitlines() == ["would remove [x]: shipped", "would remove [f]: dropped", "would remove [x]: done later"]
    assert path.read_text() == PRUNABLE and len(pt.inbox_files(path)) == 1


def test_cli_prune_dry_run_with_nothing_says_so(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [ ] open\n")
    assert run(pt, monkeypatch, capsys, "prune", "--dry-run")[1].strip() == "nothing to prune"


def test_prune_does_not_remove_a_task_queued_again_after_it_was_done(pt, monkeypatch, capsys):
    # the merge happens before the prune, and only [x]/[f] tasks are pruned: the new open copy stays
    path = write_todo(pt, "# Current\n\n- [x] same text\n")
    inbox_file(pt, "q.md", "- [ ] same text\n")
    run(pt, monkeypatch, capsys, "prune")
    assert path.read_text() == "# Current\n\n# Backlog\n\n- [ ] same text\n"


# ---- archive: prune, but the tasks go under a new dated section below the list (nvim's ,mtt)

WHEN = 1764212000.0  # any instant: the heading is what `time.strftime` makes of it
HEADING = "# " + time.strftime("%a %d %b %Y", time.localtime(WHEN))  # the day, no time
ARCHIVED = [
    "- [-] doing",
    "- [x] shipped",
    "- [f] dropped",
    "- [x] done later",
]  # fmt: skip


def test_archive_moves_the_finished_tasks_under_a_dated_section_above_the_older_ones(pt):
    lines = lines_of(PRUNABLE)
    gone = pt.do_archive(lines, WHEN)
    assert [(t.status, t.text) for t in gone] == [("x", "shipped"), ("f", "dropped"), ("x", "done later")]
    assert lines == [
        "# Current", "", "- [-] doing", "- [ ] open one", "",
        "# Backlog", "", "- [ ] later one", "- [ ] later two", "",
        HEADING, "", *ARCHIVED, "",
        "# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] an old snapshot task",
    ]  # fmt: skip


def test_archive_without_an_older_section_writes_it_at_the_end_after_a_blank_line(pt):
    lines = lines_of("# Current\n\n- [x] a\n- [ ] b\n\n# Backlog\n\n- [ ] c\n")
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "- [ ] b", "", "# Backlog", "", "- [ ] c", "", HEADING, "", "- [x] a"]


def test_archive_of_a_list_with_no_backlog_heading_puts_the_section_below_current(pt):
    lines = lines_of("# Current\n\n- [x] a\n- [ ] b\n")
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "- [ ] b", "", HEADING, "", "- [x] a"]


def test_archive_records_each_task_in_progress_and_keeps_the_task_in_the_list(pt):
    lines = lines_of("# Current\n\n- [-] one\n- [-] two\n- [x] done\n")
    pt.do_archive(lines, WHEN)
    assert lines == [
        "# Current", "", "- [-] one", "- [-] two", "",
        HEADING, "", "- [-] one", "- [-] two", "- [x] done",
    ]  # fmt: skip


def test_archive_with_nothing_finished_writes_nothing_even_with_a_task_in_progress(pt):
    text = "# Current\n\n- [-] doing\n- [ ] open\n\n# Backlog\n\n- [ ] later\n\n# Tue 24 Nov 2026 22:59:23 GMT\n\n- [x] old\n"
    lines = lines_of(text)
    assert pt.do_archive(lines, WHEN) == [] and lines == lines_of(text)


def test_the_heading_is_the_day_with_no_time(pt):
    assert re.fullmatch(r"# [A-Z][a-z]{2} \d{2} [A-Z][a-z]{2} \d{4}", pt.snapshot_heading())
    assert re.fullmatch(r"# [A-Z][a-z]{2} \d{2} [A-Z][a-z]{2} \d{4}", HEADING)


def test_the_reader_takes_the_three_shapes_of_a_dated_heading_and_nothing_else(pt):
    assert pt.snapshot_time("# Fri 27 Nov 2026") == datetime(2026, 11, 27)  # what archive writes
    assert pt.snapshot_time("# Fri 27 Nov 2026 13:30:11 GMT") == datetime(2026, 11, 27, 13, 30, 11)  # what it wrote once, and the personal list's
    assert pt.snapshot_time("# Mon 5 Jan 2026 09:15:00 GMT") == pt.snapshot_time("# Mon 05 Jan 2026 09:15:00 BST")  # one digit, padded
    assert pt.snapshot_time("# Mon 5 Jan 2026") == datetime(2026, 1, 5)
    for other in ("# Current", "# Mon 5 Foo 2026", "# Mon 5 Jan 2026 Notes", "# Mon 5 Jan 2026 9:15", "## Mon 5 Jan 2026", "Mon 5 Jan 2026"):
        assert pt.snapshot_time(other) is None, other


def test_archive_twice_on_one_day_adds_the_new_tasks_to_that_days_section(pt):
    lines = lines_of(PRUNABLE)
    pt.do_archive(lines, WHEN)
    lines[lines.index("- [ ] later one")] = "- [x] later one"
    gone = pt.do_archive(lines, WHEN + 3600)  # an hour later, same day
    assert [t.text for t in gone] == ["later one"]
    assert lines == [
        "# Current", "", "- [-] doing", "- [ ] open one", "",
        "# Backlog", "", "- [ ] later two", "",
        HEADING, "", *ARCHIVED, "- [x] later one", "",
        "# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] an old snapshot task",
    ]  # fmt: skip


def test_archive_twice_on_one_day_does_not_repeat_the_record_but_adds_a_task_started_since(pt):
    lines = lines_of("# Current\n\n- [-] one\n- [x] a\n- [ ] two\n")
    pt.do_archive(lines, WHEN)
    lines[lines.index("- [ ] two")] = "- [-] two"
    lines[lines.index("- [-] one")] = "- [x] one"
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "- [-] two", "", HEADING, "", "- [-] one", "- [-] two", "- [x] a", "- [x] one"]


def test_archive_on_the_next_day_starts_a_new_section_above_the_last_one(pt):
    lines = lines_of(PRUNABLE)
    pt.do_archive(lines, WHEN)
    lines[lines.index("- [ ] later one")] = "- [x] later one"
    pt.do_archive(lines, WHEN + 2 * 86400)
    tomorrow = "# " + time.strftime("%a %d %b %Y", time.localtime(WHEN + 2 * 86400))
    headings = [l for l in lines if l.startswith("# ")]
    assert headings == ["# Current", "# Backlog", tomorrow, HEADING, "# Tue 24 Nov 2026 22:59:23 GMT"]
    assert lines[lines.index(tomorrow) :][:4] == [tomorrow, "", "- [-] doing", "- [x] later one"]


def test_archive_merges_into_a_timed_section_of_the_same_day_and_drops_its_time(pt):
    day = time.strftime("%a %d %b %Y", time.localtime(WHEN))
    lines = lines_of(f"# Current\n\n- [x] new\n- [ ] open\n\n# {day} 02:54:54 GMT\n\n- [-] doing\n- [x] before\n\n# Tue 24 Nov 2026 22:59:23 GMT\n\n- [x] old\n")
    pt.do_archive(lines, WHEN)
    assert lines == [
        "# Current", "", "- [ ] open", "",
        HEADING, "", "- [-] doing", "- [x] before", "- [x] new", "",
        "# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] old",
    ]  # fmt: skip


def test_archive_does_not_merge_into_a_section_of_another_day_even_if_it_is_the_newest(pt):
    lines = lines_of("# Current\n\n- [x] new\n\n# Tue 24 Nov 2026 22:59:23 GMT\n\n- [x] old\n")
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "", HEADING, "", "- [x] new", "", "# Tue 24 Nov 2026 22:59:23 GMT", "", "- [x] old"]


def test_archive_merging_into_the_last_section_of_the_file_adds_no_blank_line_at_the_end(pt):
    lines = lines_of("# Current\n\n- [x] b\n- [ ] c\n")
    pt.do_archive(lines, WHEN)
    lines[lines.index("- [ ] c")] = "- [x] c"
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "", HEADING, "", "- [x] b", "- [x] c"]


def test_archive_merging_keeps_the_blank_line_before_the_older_section_and_a_heading_inside_the_section(pt):
    day = time.strftime("%a %d %b %Y", time.localtime(WHEN))
    lines = lines_of(f"# Current\n\n- [x] new\n\n# {day}\n\n- [x] before\n\n# Backlog\n\n- [ ] left by the personal route\n\n# Tue 24 Nov 2026\n\n- [x] old\n")
    pt.do_archive(lines, WHEN)
    assert lines[3:] == [
        HEADING, "", "- [x] before", "- [x] new", "",
        "# Backlog", "", "- [ ] left by the personal route", "",
        "# Tue 24 Nov 2026", "", "- [x] old",
    ]  # fmt: skip


def test_archive_does_not_merge_into_a_heading_that_is_not_a_date(pt):
    lines = lines_of("# Current\n\n- [x] new\n\n# Ideas\n\n- [ ] not a snapshot\n")
    pt.do_archive(lines, WHEN)
    assert [l for l in lines if l.startswith("# ")] == ["# Current", "# Ideas", HEADING]


def test_archive_writes_below_a_heading_of_the_users_so_it_stays_next_to_the_list(pt):
    older = "# Tue 24 Nov 2026 22:59:23 GMT"
    lines = lines_of(f"# Current\n\n- [x] new\n- [ ] open\n\n# Backlog\n\n- [ ] later\n\n# Paused\n\n- [ ] parked\n\n{older}\n\n- [x] old\n")
    pt.do_archive(lines, WHEN)
    assert lines == [
        "# Current", "", "- [ ] open", "",
        "# Backlog", "", "- [ ] later", "",
        "# Paused", "", "- [ ] parked", "",
        HEADING, "", "- [x] new", "",
        older, "", "- [x] old",
    ]  # fmt: skip


def test_archive_below_a_heading_of_the_users_that_ends_the_file_adds_the_blank_line_before_the_section(pt):
    lines = lines_of("# Current\n\n- [x] new\n\n# Paused\n\n- [ ] parked\n")
    pt.do_archive(lines, WHEN)
    assert lines == ["# Current", "", "", "# Paused", "", "- [ ] parked", "", HEADING, "", "- [x] new"]


def test_archive_skips_every_heading_of_the_users_before_the_first_dated_one(pt):
    lines = lines_of("# Current\n\n- [x] new\n\n# Paused\n\n- [ ] a\n\n# Ideas\n\n- [ ] b\n\n# Tue 24 Nov 2026\n\n- [x] old\n")
    pt.do_archive(lines, WHEN)
    assert [l for l in lines if l.startswith("# ")] == ["# Current", "# Paused", "# Ideas", HEADING, "# Tue 24 Nov 2026"]
    assert lines[lines.index("# Ideas") :] == ["# Ideas", "", "- [ ] b", "", HEADING, "", "- [x] new", "", "# Tue 24 Nov 2026", "", "- [x] old"]


def test_archive_twice_on_one_day_below_a_heading_of_the_users_adds_to_the_same_section(pt):
    lines = lines_of("# Current\n\n- [x] a\n- [ ] b\n\n# Paused\n\n- [ ] parked\n")
    pt.do_archive(lines, WHEN)
    lines[lines.index("- [ ] b")] = "- [x] b"
    pt.do_archive(lines, WHEN + 3600)
    assert lines == ["# Current", "", "", "# Paused", "", "- [ ] parked", "", HEADING, "", "- [x] a", "- [x] b"]


def test_archive_leaves_the_heading_of_the_users_and_its_tasks_unread_and_unchanged(pt):
    lines = lines_of("# Current\n\n- [x] new\n- [-] doing\n\n# Paused\n\n- [x] parked and done\n- [ ] parked\n")
    gone = pt.do_archive(lines, WHEN)
    assert [t.text for t in gone] == ["new"]
    assert lines[lines.index("# Paused") : lines.index(HEADING)] == ["# Paused", "", "- [x] parked and done", "- [ ] parked", ""]


def test_archive_then_rotating_leaves_a_heading_of_the_users_where_it_was(pt):
    lines = lines_of("# Current\n\n- [x] new\n- [ ] open\n\n# Paused\n\n- [ ] parked\n")
    pt.do_archive(lines, WHEN)
    pt.do_rotate(lines, archive_dir(pt), date.fromtimestamp(WHEN) + timedelta(days=60))
    assert pt.tidy(lines) == lines_of("# Current\n\n- [ ] open\n\n# Paused\n\n- [ ] parked\n")


def test_cli_archive_twice_on_one_day_keeps_one_section_and_a_second_run_with_news_adds_to_it(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    run(pt, monkeypatch, capsys, "archive")
    path.write_text(path.read_text().replace("- [ ] later two", "- [x] later two"))
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0 and out.startswith("archived 1 done") and "later two" in out
    text = path.read_text()
    today = "# " + time.strftime("%a %d %b %Y")
    assert text.count(today + "\n") == 1 and text.index("- [x] done later") < text.index("- [x] later two") < text.index("# Tue 24 Nov 2026")
    assert [t.text for t in pt.parse(lines_of(text))] == ["doing", "open one", "later one"]


def test_the_archived_tasks_change_no_count_number_or_selection_of_the_list(pt):
    lines = lines_of(PRUNABLE)
    before = [t.text for t in pt.parse(lines) if t.status not in pt.FINISHED]
    pt.do_archive(lines, WHEN)
    assert [t.text for t in pt.parse(lines)] == before  # the copy of "doing" and the finished ones are below the list
    assert [t.text for t in pt.parse(lines, live=False) if t.text == "doing"] == ["doing", "doing"]


def test_cli_archive_writes_the_section_and_names_what_went(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0
    assert out.strip() == "archived 3 done, dropped or moved task(s) under a dated section: shipped | dropped | done later"
    lines = path.read_text().splitlines()
    heading = [i for i, line in enumerate(lines) if re.fullmatch(r"# \w{3} \d{2} \w{3} \d{4}( \d{2}:\d{2}:\d{2} \S+)?", line)]
    assert [lines[i] for i in heading][-1] == "# Tue 24 Nov 2026 22:59:23 GMT" and len(heading) == 2
    assert lines[heading[0] + 2 : heading[1] - 1] == ARCHIVED
    assert "- [x] shipped" not in lines[: heading[0]]


def test_cli_archive_twice_adds_a_section_only_when_something_new_finished(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    run(pt, monkeypatch, capsys, "archive")
    once = path.read_text()
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0 and out.strip() == "nothing to archive" and path.read_text() == once


def test_cli_list_and_head_do_not_see_the_archived_tasks(pt, monkeypatch, capsys):
    write_todo(pt, PRUNABLE)
    run(pt, monkeypatch, capsys, "archive")
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "shipped" not in out and "done later" not in out and "an old snapshot task" not in out
    head = run(pt, monkeypatch, capsys, "head")[1]
    assert "doing" in head and "open one" in head and head.count("doing") == 1  # the copy in the section is not a second task


def test_cli_archive_with_nothing_to_archive_says_so_and_keeps_the_file_byte_identical(pt, monkeypatch, capsys):
    text = "# Current\n\n- [-] doing\n\n# Backlog\n\n- [ ] later\n"
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0 and out.strip() == "nothing to archive" and path.read_text() == text


def test_cli_archive_merges_the_inbox_first_and_keeps_what_it_merged(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    inbox_file(pt, "q.md", "- [ ] queued from elsewhere\n")
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0 and "imported 1 task(s)" in out and "archived 3" in out
    assert "- [ ] queued from elsewhere" in path.read_text() and pt.inbox_files(path) == []


def test_cli_archive_dry_run_names_the_tasks_and_writes_nothing(pt, monkeypatch, capsys):
    path = write_todo(pt, PRUNABLE)
    inbox_file(pt, "q.md", "- [ ] waiting in todo.d\n")  # a dry run does not merge either
    code, out, _ = run(pt, monkeypatch, capsys, "archive", "--dry-run")
    assert code == 0
    assert out.splitlines() == ["would archive [x]: shipped", "would archive [f]: dropped", "would archive [x]: done later"]
    assert path.read_text() == PRUNABLE and len(pt.inbox_files(path)) == 1


def test_cli_archive_dry_run_with_nothing_says_so(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [ ] open\n")
    assert run(pt, monkeypatch, capsys, "archive", "--dry-run")[1].strip() == "nothing to archive"


def test_a_task_queued_again_after_it_was_archived_is_added_to_the_list_not_dropped(pt, monkeypatch, capsys):
    # the section below the list is not read, so its text does not make the queued copy look like a duplicate
    path = write_todo(pt, "# Current\n\n- [x] same text\n")
    run(pt, monkeypatch, capsys, "archive")
    inbox_file(pt, "q.md", "- [ ] same text\n")
    run(pt, monkeypatch, capsys, "import")
    assert tasks_in(path.read_text())[0:2] == ["- [ ] same text", "- [x] same text"]
    assert path.read_text().startswith("# Current\n\n# Backlog\n\n- [ ] same text\n")


# ---- rotate: dated sections older than 30 days leave for todo.archive/<year>.md, as the personal list's do

TODAY = date(2026, 11, 27)
ROTATING = """\
# Current

- [-] doing
- [ ] open one

# Backlog

- [ ] later one

# Fri 27 Nov 2026 13:30:11 GMT

- [-] doing
- [x] new one

# Wed 28 Oct 2026 00:00:00 GMT

- [x] just inside the 30 days

# Tue 27 Oct 2026 23:59:59 GMT

- [x] just outside the 30 days

# Backlog

- [ ] a backlog the personal route left under a snapshot

# Mon 5 Jan 2026 09:15:00 GMT

- [x] last year's task

# Mon 20 Oct 2025 08:00:00 BST

- [f] an older year
"""
OUTSIDE = """\
# Tue 27 Oct 2026 23:59:59 GMT

- [x] just outside the 30 days

# Backlog

- [ ] a backlog the personal route left under a snapshot"""
LAST_YEAR = "# Mon 5 Jan 2026 09:15:00 GMT\n\n- [x] last year's task"


def archive_dir(pt):
    return pt.proj / "todo.archive"


def test_rotate_moves_only_the_sections_older_than_the_cutoff_and_leaves_the_rest_as_it_was(pt):
    lines = lines_of(ROTATING)
    gone = pt.do_rotate(lines, archive_dir(pt), TODAY)
    assert [w.strftime("%F") for w, *_ in gone] == ["2026-10-27", "2026-01-05", "2025-10-20"]
    everything = lines_of(ROTATING)
    assert lines == everything[: everything.index("# Tue 27 Oct 2026 23:59:59 GMT")]  # the list, today's section and the one just inside the 30 days, as they were


def test_rotate_writes_a_file_per_year_with_the_whole_section_including_a_heading_inside_it(pt):
    pt.do_rotate(lines_of(ROTATING), archive_dir(pt), TODAY)
    assert (archive_dir(pt) / "2026.md").read_text() == OUTSIDE + "\n\n" + LAST_YEAR + "\n"
    assert (archive_dir(pt) / "2025.md").read_text() == "# Mon 20 Oct 2025 08:00:00 BST\n\n- [f] an older year\n"


def test_rotate_merges_into_an_existing_year_file_newest_first_and_without_duplicates(pt):
    folder = archive_dir(pt)
    folder.mkdir()
    (folder / "2026.md").write_text("# Mon 5 Jan 2026 09:15:00 GMT\n\n- [x] last year's task\n\n# Sun 4 Jan 2026 09:15:00 GMT\n\n- [x] the oldest\n")
    pt.do_rotate(lines_of(ROTATING), folder, TODAY)
    headings = [l for l in (folder / "2026.md").read_text().splitlines() if l.startswith("# ") and l != "# Backlog"]
    assert headings == ["# Tue 27 Oct 2026 23:59:59 GMT", "# Mon 5 Jan 2026 09:15:00 GMT", "# Sun 4 Jan 2026 09:15:00 GMT"]
    pt.do_rotate(lines_of(ROTATING), folder, TODAY)  # the same sections again (a run that died before the list was written)
    assert (folder / "2026.md").read_text().count("last year's task") == 1


def test_rotate_sorts_date_only_and_timed_sections_together_in_a_year_file(pt):
    folder = archive_dir(pt)
    folder.mkdir()
    (folder / "2026.md").write_text("# Mon 5 Jan 2026 09:15:00 GMT\n\n- [x] timed\n\n# Sun 4 Jan 2026\n\n- [x] date only\n")
    text = "# Current\n\n- [ ] a\n\n# Tue 6 Jan 2026\n\n- [x] newer date only\n\n# Mon 5 Jan 2026\n\n- [x] same day, no time\n"
    pt.do_rotate(lines_of(text), folder, TODAY)
    headings = [l for l in (folder / "2026.md").read_text().splitlines() if l.startswith("# ")]
    assert headings == ["# Tue 6 Jan 2026", "# Mon 5 Jan 2026 09:15:00 GMT", "# Mon 5 Jan 2026", "# Sun 4 Jan 2026"]


def test_cli_rotate_names_a_date_only_section_without_a_time_and_a_timed_one_with_it(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [ ] a\n\n# Tue 6 Jan 2026\n\n- [x] one\n\n# Mon 5 Jan 2026 09:15:00 GMT\n\n- [x] two\n")
    code, out, _ = run(pt, monkeypatch, capsys, "rotate")
    assert code == 0 and out.strip().endswith(": Tue 06 Jan 2026 | Mon 05 Jan 2026 09:15:00")


def test_rotate_keeps_what_stands_above_the_first_dated_heading_of_a_year_file(pt):
    folder = archive_dir(pt)
    folder.mkdir()
    (folder / "2026.md").write_text("<!-- kept by hand -->\n\n# Sun 4 Jan 2026 09:15:00 GMT\n\n- [x] the oldest\n")
    pt.do_rotate(lines_of(ROTATING), folder, TODAY)
    assert (folder / "2026.md").read_text().startswith("<!-- kept by hand -->\n\n# Tue 27 Oct 2026 23:59:59 GMT\n")


def test_rotate_with_nothing_old_changes_nothing_and_creates_no_folder(pt):
    lines = lines_of(ROTATING)
    assert pt.do_rotate(lines, archive_dir(pt), date(2026, 11, 28), days=365 * 2 + 30) == []
    assert lines == lines_of(ROTATING) and not archive_dir(pt).exists()


def test_rotate_leaves_a_heading_that_is_not_a_date_and_the_tasks_under_it(pt):
    text = "# Current\n\n- [ ] a\n\n# Ideas\n\n- [ ] not a snapshot\n\n# Mon 5 Jan 2026 09:15:00 GMT\n\n- [x] old\n"
    lines = lines_of(text)
    pt.do_rotate(lines, archive_dir(pt), TODAY)
    assert pt.tidy(lines) == lines_of("# Current\n\n- [ ] a\n\n# Ideas\n\n- [ ] not a snapshot\n")


def test_rotate_leaves_a_heading_of_the_users_under_an_old_section_and_its_tasks_in_the_list(pt):
    """A `# Paused` the user put under a dated section: rotating that section took its open tasks out of the list."""
    text = (
        "# Current\n\n- [ ] a\n\n# Mon 5 Jan 2026\n\n- [x] old\n\n# Backlog\n\n- [ ] a snapshot's copy\n\n"
        "# Paused\n\n- [ ] parked\n- [x] parked and done\n\n# Sun 4 Jan 2026\n\n- [x] older\n"
    )
    lines = lines_of(text)
    assert [w.day for w, *_ in pt.do_rotate(lines, archive_dir(pt), TODAY)] == [5, 4]
    assert pt.tidy(lines) == lines_of("# Current\n\n- [ ] a\n\n# Paused\n\n- [ ] parked\n- [x] parked and done\n")
    assert (archive_dir(pt) / "2026.md").read_text() == (
        "# Mon 5 Jan 2026\n\n- [x] old\n\n# Backlog\n\n- [ ] a snapshot's copy\n\n# Sun 4 Jan 2026\n\n- [x] older\n"
    )  # the copy still goes with its snapshot; the user's own heading stops the section
    assert pt.do_rotate(lines, archive_dir(pt), TODAY) == []  # nothing left to rotate: the heading is not a section


def test_rotate_accepts_the_one_digit_day_of_the_personal_route_and_the_padded_one_of_archive(pt):
    assert pt.snapshot_time("# Mon 5 Jan 2026 09:15:00 GMT") == pt.snapshot_time("# Mon 05 Jan 2026 09:15:00 BST")
    assert pt.snapshot_time("# Current") is None and pt.snapshot_time("# Mon 5 Foo 2026 09:15:00 GMT") is None


def test_archive_then_rotating_everything_gives_back_exactly_the_list(pt):
    lines = lines_of(PRUNABLE)
    pt.do_archive(lines, WHEN)
    pt.do_rotate(lines, archive_dir(pt), date(2030, 1, 1))
    assert pt.tidy(lines) == [  # what is written: no blank line left dangling where the sections were
        "# Current", "", "- [-] doing", "- [ ] open one", "",
        "# Backlog", "", "- [ ] later one", "- [ ] later two",
    ]  # fmt: skip


def test_rotate_does_not_change_a_count_number_or_selection_of_the_list(pt):
    before = pt.render_head(pt.parse(lines_of(ROTATING)), None, "p")
    lines = lines_of(ROTATING)
    pt.do_rotate(lines, archive_dir(pt), TODAY)
    assert pt.render_head(pt.parse(lines), None, "p") == before


def test_rotate_that_cannot_write_the_archive_raises_and_leaves_the_lines_alone(pt):
    (pt.proj / "todo.archive").write_text("a file where the folder should be")
    lines = lines_of(ROTATING)
    with pytest.raises(pt.TodoError, match="nothing was moved"):
        pt.do_rotate(lines, archive_dir(pt), TODAY)
    assert lines == lines_of(ROTATING)


def ago(days):
    """A dated heading for a section written `days` days ago, in the shape `archive` writes (the day, no time)."""
    return "# " + time.strftime("%a %d %b %Y", time.localtime(time.time() - days * 86400))


def aged(*days):
    """A list with one section per age (days), each holding one done task named after its age."""
    sections = "\n\n".join(f"{ago(d)}\n\n- [x] done {d} days ago" for d in days)
    return f"# Current\n\n- [ ] a\n\n# Backlog\n\n- [ ] b\n\n{sections}\n"


def test_cli_rotate_moves_the_old_sections_into_the_archive_next_to_the_list_and_names_them(pt, monkeypatch, capsys):
    path = write_todo(pt, aged(1, 29, 31, 400))
    code, out, _ = run(pt, monkeypatch, capsys, "rotate")
    assert code == 0 and out.startswith("rotated 2 dated section(s) older than 30 days into todo.archive/: ")
    left = path.read_text()
    assert "done 1 days ago" in left and "done 29 days ago" in left
    assert "done 31 days ago" not in left and "done 400 days ago" not in left
    archived = "".join(f.read_text() for f in archive_dir(pt).glob("*.md"))
    assert "done 31 days ago" in archived and "done 400 days ago" in archived and "done 29" not in archived
    again = path.read_text()
    assert run(pt, monkeypatch, capsys, "rotate")[1].strip() == "nothing to rotate" and path.read_text() == again  # a second run is a no-op


def test_cli_rotate_days_and_the_environment_change_the_cutoff(pt, monkeypatch, capsys):
    text = aged(1, 29, 31)
    path = write_todo(pt, text)
    assert run(pt, monkeypatch, capsys, "rotate", "--dry-run", "--days", "10000")[1].strip() == "nothing to rotate"
    monkeypatch.setenv("TODO_KEEP_DAYS", "x")
    code, _, err = run(pt, monkeypatch, capsys, "rotate")
    assert code == 1 and "TODO_KEEP_DAYS" in err and path.read_text() == text
    monkeypatch.setenv("TODO_KEEP_DAYS", "10000")
    assert run(pt, monkeypatch, capsys, "rotate")[1].strip() == "nothing to rotate"
    monkeypatch.setenv("TODO_KEEP_DAYS", "10000")
    assert run(pt, monkeypatch, capsys, "rotate", "--days", "0")[1].startswith("rotated 3 dated section(s) older than 0 days")  # the flag wins
    assert path.read_text() == "# Current\n\n- [ ] a\n\n# Backlog\n\n- [ ] b\n"  # nothing but the list is left


def test_cli_rotate_dry_run_names_the_sections_and_writes_nothing(pt, monkeypatch, capsys):
    text = aged(1, 31)
    path = write_todo(pt, text)
    code, out, _ = run(pt, monkeypatch, capsys, "rotate", "--dry-run")
    year = time.strftime("%Y", time.localtime(time.time() - 31 * 86400))
    assert code == 0 and out.splitlines() == [f"would rotate to todo.archive/{year}.md: {ago(31)[2:]}"]
    assert path.read_text() == text and not archive_dir(pt).exists()


def test_cli_rotate_merges_the_inbox_first_and_keeps_what_it_merged(pt, monkeypatch, capsys):
    path = write_todo(pt, aged(31))
    inbox_file(pt, "q.md", "- [ ] queued\n")
    code, out, _ = run(pt, monkeypatch, capsys, "rotate")
    assert code == 0 and "imported 1 task(s)" in out and "- [ ] queued" in path.read_text()


# ---- fold: one section per day below the list, for lists written before `archive` made the heading the day

FOLDING = """\
# Current

- [-] doing
- [ ] open

# Backlog

- [ ] later

# Sat 28 Nov 2026

- [-] doing
- [x] third

# Fri 27 Nov 2026 20:06:47 GMT

- [-] doing
- [-] also
- [x] second

# Fri 27 Nov 2026 11:06:58 GMT

- [x] first

# Thu 26 Nov 2026 18:56:19 GMT

- [x] lone timed

# Wed 25 Nov 2026

- [x] lone date-only
"""
FOLDED = [
    "# Current", "", "- [-] doing", "- [ ] open", "", "# Backlog", "", "- [ ] later", "",
    "# Sat 28 Nov 2026", "", "- [-] doing", "- [x] third", "",
    "# Fri 27 Nov 2026", "", "- [-] doing", "- [-] also", "- [x] first", "- [x] second", "",
    "# Thu 26 Nov 2026", "", "- [x] lone timed", "",
    "# Wed 25 Nov 2026", "", "- [x] lone date-only",
]  # fmt: skip


def test_fold_joins_the_sections_of_a_day_oldest_first_with_the_record_once_and_the_date_only_heading(pt):
    lines = lines_of(FOLDING)
    assert pt.do_fold(lines) == [(date(2026, 11, 27), 2), (date(2026, 11, 26), 1)]
    assert lines == FOLDED


def test_fold_takes_the_order_from_the_file_not_from_the_time_in_the_heading(pt):
    # a date-only heading reads as midnight, which would make the newest section the oldest
    lines = lines_of("# Current\n\n- [ ] a\n\n# Fri 27 Nov 2026\n\n- [-] r\n- [x] newest\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [-] r\n- [x] middle\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] oldest\n")
    pt.do_fold(lines)
    assert lines == ["# Current", "", "- [ ] a", "", "# Fri 27 Nov 2026", "", "- [-] r", "- [x] oldest", "- [x] middle", "- [x] newest"]


def test_fold_keeps_a_finished_task_that_was_archived_twice_that_day_and_drops_only_a_repeated_record_line(pt):
    lines = lines_of("# Current\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [-] r\n- [x] same\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [-] r\n- [x] same\n")
    pt.do_fold(lines)
    assert lines == ["# Current", "", "# Fri 27 Nov 2026", "", "- [-] r", "- [x] same", "- [x] same"]


def test_fold_adds_the_records_a_later_section_has_after_the_earlier_ones(pt):
    lines = lines_of("# Current\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [-] b\n- [-] c\n- [x] two\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [-] a\n- [-] b\n- [x] one\n")
    pt.do_fold(lines)
    assert lines[2:] == ["# Fri 27 Nov 2026", "", "- [-] a", "- [-] b", "- [-] c", "- [x] one", "- [x] two"]


def test_fold_turns_a_lone_timed_heading_into_the_day_and_leaves_a_lone_date_only_section_byte_for_byte(pt):
    lines = lines_of("# Current\n\n# Sat 28 Nov 2026\n\n- [x] a\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] b\n")
    assert pt.do_fold(lines) == [(date(2026, 11, 27), 1)]
    assert lines == ["# Current", "", "# Sat 28 Nov 2026", "", "- [x] a", "", "# Fri 27 Nov 2026", "", "- [x] b"]


def test_fold_with_nothing_to_join_changes_nothing_not_even_the_blank_lines_at_the_end(pt):
    lines = lines_of("# Current\n\n- [ ] a\n\n# Sat 28 Nov 2026\n\n- [x] a\n\n# Fri 27 Nov 2026\n\n- [x] b\n\n")
    before = list(lines)
    assert pt.do_fold(lines) == [] and lines == before
    folded = lines_of(FOLDING)
    pt.do_fold(folded)
    assert pt.do_fold(folded) == [] and folded == FOLDED  # a second run is a no-op


def test_fold_keeps_the_blank_lines_the_file_ends_with(pt):
    lines = lines_of(FOLDING) + ["", ""]
    pt.do_fold(lines)
    assert lines == FOLDED + ["", ""]
    lines = lines_of("# Current\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [x] a\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] b\n\n")
    pt.do_fold(lines)
    assert lines == ["# Current", "", "# Fri 27 Nov 2026", "", "- [x] b", "- [x] a", ""]


def test_fold_leaves_a_section_with_another_heading_inside_it_and_joins_the_rest_of_its_day(pt):
    lines = lines_of(
        "# Current\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [x] a\n\n# Backlog\n\n- [ ] left by the personal route\n\n"
        "# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] b\n\n# Fri 27 Nov 2026 01:00:00 GMT\n\n- [x] c\n"
    )
    assert pt.do_fold(lines) == [(date(2026, 11, 27), 2)]
    assert lines[2:] == [
        "# Fri 27 Nov 2026 13:00:00 GMT", "", "- [x] a", "", "# Backlog", "", "- [ ] left by the personal route", "",
        "# Fri 27 Nov 2026", "", "- [x] c", "- [x] b",
    ]  # fmt: skip


def test_fold_does_not_touch_the_live_list_even_with_finished_tasks_in_it(pt):
    lines = lines_of("# Current\n\n- [x] a\n- [ ] b\n\n# Backlog\n\n- [ ] c\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] d\n")
    pt.do_fold(lines)
    assert lines == ["# Current", "", "- [x] a", "- [ ] b", "", "# Backlog", "", "- [ ] c", "", "# Fri 27 Nov 2026", "", "- [x] d"]


def test_fold_leaves_a_dated_section_with_a_heading_that_is_not_a_date_below_it_as_it_is(pt):
    text = "# Current\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [x] d\n\n# Ideas\n\n- [ ] e\n"
    lines = lines_of(text)
    assert pt.do_fold(lines) == [] and lines == lines_of(text)


def test_fold_loses_no_line_but_a_repeated_record_line(pt):
    from collections import Counter

    def body(lines):
        return Counter(line for line in lines if line.strip() and not line.startswith("# "))

    lines = lines_of(FOLDING)
    kept = body(lines)
    pt.do_fold(lines)
    assert body(lines) == kept  # no day of FOLDING repeats a record line: nothing at all is lost
    twice = lines_of("# Current\n\n# Fri 27 Nov 2026 13:00:00 GMT\n\n- [-] r\n- [-] s\n- [x] a\n\n# Fri 27 Nov 2026 02:00:00 GMT\n\n- [-] r\n- [x] b\n")
    kept = body(twice)
    pt.do_fold(twice)
    assert kept - body(twice) == Counter({"- [-] r": 1}) and not (body(twice) - kept)
    lines = lines_of(FOLDING)
    pt.do_fold(lines)
    headings = [line for line in lines if line.startswith("# ") and line not in ("# Current", "# Backlog")]
    assert len(headings) == len(set(headings)) == 4 and not any(re.search(r"\d\d:\d\d", h) for h in headings)


def test_cli_fold_dry_run_names_the_days_and_writes_nothing_then_fold_does_it_once(pt, monkeypatch, capsys):
    path = write_todo(pt, FOLDING)
    code, out, _ = run(pt, monkeypatch, capsys, "fold", "--dry-run")
    assert code == 0 and out.strip() == "would fold 3 dated section(s) into 2: Fri 27 Nov 2026 (2) | Thu 26 Nov 2026 (1)"
    assert path.read_text() == FOLDING
    code, out, _ = run(pt, monkeypatch, capsys, "fold")
    assert code == 0 and out.strip() == "folded 3 dated section(s) into 2, one per day: Fri 27 Nov 2026 (2) | Thu 26 Nov 2026 (1)"
    assert path.read_text().splitlines() == FOLDED and path.read_text().endswith("\n")
    again = path.read_text()
    assert run(pt, monkeypatch, capsys, "fold")[1].strip() == "nothing to fold" and path.read_text() == again
    assert run(pt, monkeypatch, capsys, "fold", "--dry-run")[1].strip() == "nothing to fold"


def test_cli_fold_merges_the_inbox_first_and_keeps_what_it_merged(pt, monkeypatch, capsys):
    path = write_todo(pt, FOLDING)
    inbox_file(pt, "q.md", "- [ ] queued\n")
    code, out, _ = run(pt, monkeypatch, capsys, "fold")
    assert code == 0 and "imported 1 task(s)" in out and "- [ ] queued" in path.read_text()


def test_fold_does_not_change_a_count_number_or_selection_of_the_list(pt):
    lines = lines_of(FOLDING)
    before = [(t.idx, t.section, t.status, t.text) for t in pt.parse(lines)]
    pt.do_fold(lines)
    assert [(t.idx, t.section, t.status, t.text) for t in pt.parse(lines)] == before


# ---- the dated snapshots below the list are not part of it

# An older nvim `,mtt` archived under dated headings; `Aurelian/TODO.md` still had two. Their tasks are copies, so
# nothing may count, number, select, title, reorder or demote them. The snapshot's own order is not the fmt order.
SNAPSHOTS = """\
# Current

- [-] doing
- [ ] open one

# Backlog

- [ ] later one

# Tue 24 Nov 2026 23:08:37 GMT

- [x] stale done copy
- [ ] stale open copy
- [-] stale doing copy

# Backlog

- [ ] a backlog under a dated heading
"""


def test_parse_stops_at_the_first_heading_that_is_not_current_or_backlog(pt):
    texts = [t.text for t in pt.parse(lines_of(SNAPSHOTS))]
    assert texts == ["doing", "open one", "later one"]  # the second "# Backlog" is under the dated heading: not live
    everything = [t.text for t in pt.parse(lines_of(SNAPSHOTS), live=False)]
    assert everything[3:] == ["stale done copy", "stale open copy", "stale doing copy", "a backlog under a dated heading"]


def test_parse_reads_tasks_above_any_heading_as_live(pt):
    assert [t.text for t in pt.parse(["- [ ] loose", "", "# Current", "", "- [ ] a", "# Old", "- [ ] copy"])] == ["loose", "a"]


def test_head_counts_only_the_list(pt):
    head = pt.render_head(pt.parse(lines_of(SNAPSHOTS)), None, "Aurelian")
    assert head.splitlines()[0] == "Aurelian: 1 in progress · 2 open · 0 done"
    assert "stale" not in head


def test_the_hook_injects_a_head_without_the_snapshots(pt):
    write_todo(pt, SNAPSHOTS)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))["hookSpecificOutput"]
    assert "proj: 1 in progress · 2 open · 0 done" in out["additionalContext"]
    assert out["sessionTitle"] == "▸ doing"


def test_a_number_or_a_text_never_selects_a_snapshot_task(pt):
    tasks = pt.parse(lines_of(SNAPSHOTS))
    with pytest.raises(pt.TodoError, match=r"no open task 4 \(there are 3\)"):
        pt.select(tasks, "4")
    with pytest.raises(pt.TodoError, match="no open task matches"):
        pt.select(tasks, "stale open copy")
    assert pt.select(tasks, None).text == "doing"  # and the stale [-] does not make it two


def test_start_never_touches_a_snapshot_and_only_puts_back_the_lists_own_in_progress_tasks(pt, monkeypatch, capsys):
    path = write_todo(pt, SNAPSHOTS)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "open one")  # plain: the other session's [-] stays
    assert code == 0 and "back to" not in out and "- [-] doing" in path.read_text()
    snapshot = path.read_text().split("# Tue 24 Nov 2026 23:08:37 GMT")[1]
    code, out, _ = run(pt, monkeypatch, capsys, "start", "--only", "later one")
    assert code == 0 and "back to [ ]: open one" in out and "back to [ ]: doing" in out and "stale" not in out
    assert tasks_in(path.read_text())[:3] == ["- [-] later one", "- [ ] open one", "- [ ] doing"]
    assert path.read_text().split("# Tue 24 Nov 2026 23:08:37 GMT")[1] == snapshot  # the copies' [-] is still there
    assert "- [-] stale doing copy" in snapshot


def test_the_title_ignores_a_snapshot_in_progress_task(pt):
    text = "# Current\n\n- [ ] a\n\n# Tue 24 Nov 2026 23:08:37 GMT\n\n- [-] stale doing copy\n"
    assert pt.wanted_title(pt.parse(lines_of(text)), None) is None


def test_cli_list_shows_neither_open_nor_finished_snapshot_tasks(pt, monkeypatch, capsys):
    write_todo(pt, SNAPSHOTS)
    assert run(pt, monkeypatch, capsys, "list")[1].count("\n") == 3  # doing, open one, later one
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "stale" not in out and "a backlog under" not in out
    assert "stale" not in run(pt, monkeypatch, capsys, "up-next")[1]


def test_start_with_nothing_new_in_the_list_does_not_pick_a_snapshot_task(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [x] done\n\n# Tue 24 Nov 2026 23:08:37 GMT\n\n- [ ] stale open copy\n")
    before = path.read_text()
    code, _, err = run(pt, monkeypatch, capsys, "start")
    assert code == 1 and "nothing new to start" in err and path.read_text() == before


def test_start_only_leaves_a_snapshot_in_progress_task_alone(pt, monkeypatch, capsys):
    path = write_todo(pt, SNAPSHOTS)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "open one", "--only")
    assert code == 0 and "back to [ ]: doing" in out and "stale doing copy" not in out
    assert "- [-] stale doing copy" in path.read_text()


def test_done_by_number_stays_inside_the_list(pt, monkeypatch, capsys):
    path = write_todo(pt, SNAPSHOTS)
    assert run(pt, monkeypatch, capsys, "done", "3")[0] == 0  # the last open task of the list
    assert run(pt, monkeypatch, capsys, "done", "3")[0] == 1  # the stale [ ] copy is not number 3 now
    assert "- [ ] stale open copy" in path.read_text()


def test_fmt_and_sort_leave_the_snapshot_order_alone(pt):
    lines = lines_of(SNAPSHOTS)
    out = pt.do_fmt(lines, rank=sorted)
    cut = lines.index("# Tue 24 Nov 2026 23:08:37 GMT")
    assert out[cut:] == lines[cut:]
    assert tasks_in("\n".join(out))[:3] == ["- [-] doing", "- [ ] open one", "- [ ] later one"]  # the list itself is still grouped


def test_a_task_queued_in_todo_d_is_added_though_a_snapshot_holds_its_text(pt, monkeypatch, capsys):
    path = write_todo(pt, SNAPSHOTS)
    inbox_file(pt, "q.md", "- [ ] stale open copy\n")
    code, out, _ = run(pt, monkeypatch, capsys, "add", "mine")
    assert code == 0 and "imported 1 task(s)" in out
    text = path.read_text()
    assert text.index("- [ ] stale open copy") < text.index("# Tue 24 Nov 2026")  # in the list, above the snapshot
    assert text.count("- [ ] stale open copy") == 2  # the snapshot's own copy is untouched


def test_the_inbox_keeps_reading_every_heading_of_a_fragment(pt):
    tasks = pt.inbox_tasks(lines_of("# Thursday 19 Nov\n\n- [ ] from a dated fragment\n\n# Current\n\n- [ ] now\n"))
    assert tasks == [("Backlog", "- [ ] from a dated fragment"), ("Current", "- [ ] now")]


def test_prune_ignores_a_backlog_under_a_dated_heading(pt):
    lines = lines_of("# Current\n\n- [x] a\n\n# Old\n\n- [x] copy\n\n# Backlog\n\n- [x] also a copy\n")
    assert [t.text for t in pt.do_prune(lines)] == ["a"]


def test_a_new_task_goes_into_the_list_not_under_a_backlog_heading_below_a_snapshot(pt, monkeypatch, capsys):
    # the shape nvim's `,mtt` left when Current was empty: `# Backlog` below the new dated heading
    path = write_todo(pt, "# Current\n\n- [ ] a\n\n# Tue 24 Nov 2026 23:08:37 GMT\n\n- [x] copy\n\n# Backlog\n\n- [ ] b\n")
    assert run(pt, monkeypatch, capsys, "add", "fresh")[0] == 0
    lines = lines_of(path.read_text())
    cut = lines.index("# Tue 24 Nov 2026 23:08:37 GMT")
    assert lines[:cut] == ["# Current", "", "- [ ] a", "", "# Backlog", "", "- [ ] fresh", ""]  # a real # Backlog, above it
    assert lines[cut:] == ["# Tue 24 Nov 2026 23:08:37 GMT", "", "- [x] copy", "", "# Backlog", "", "- [ ] b"]  # untouched


def test_add_current_and_start_keep_the_snapshots_where_they_are(pt, monkeypatch, capsys):
    path = write_todo(pt, SNAPSHOTS)
    assert run(pt, monkeypatch, capsys, "add", "--current", "urgent")[0] == 0
    assert run(pt, monkeypatch, capsys, "start", "later")[0] == 0
    text = path.read_text()
    assert text.index("- [ ] urgent") < text.index("# Tue 24 Nov 2026")
    assert text.endswith(SNAPSHOTS[SNAPSHOTS.index("# Tue 24 Nov 2026") :])  # byte for byte


# ---- characters Python reads as line breaks or blanks and the editor does not -------------------------------------
# nvim's `,mta` runs `s.todo start N` and launches Claude only when the `started:` text is the one under the cursor.
# str.splitlines() cut a task at U+2028 and friends (and the rewrite saved the cut), and Python's `\s` stripped a
# trailing NBSP that Lua's `%s` keeps, so `,mta` refused such a task ("s.todo started X, not Y").

BREAKS = [
    pytest.param(" ", id="line-separator"),
    pytest.param(" ", id="paragraph-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\x0c", id="form-feed"),
    pytest.param("\x0b", id="vertical-tab"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\r", id="lone-cr"),
]


def _list_bytes(pt, text):
    path = pt.proj / "TODO.md"
    path.write_bytes(text.encode("utf-8"))  # byte for byte: no newline translation on the way in
    return path


@pytest.mark.parametrize("char", BREAKS)
def test_start_keeps_a_task_that_holds_a_line_break_character_in_one_piece(pt, monkeypatch, capsys, char):
    task = f"before{char}after"
    path = _list_bytes(pt, f"# Current\n\n- [ ] first\n- [ ] {task}\n- [ ] last\n\n# Backlog\n\n- [ ] later\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "2")
    assert code == 0 and f"started: {task}\n" in out
    assert path.read_bytes().decode("utf-8") == (
        f"# Current\n\n- [-] {task}\n- [ ] first\n- [ ] last\n\n# Backlog\n\n- [ ] later\n"
    )


@pytest.mark.parametrize("char", BREAKS)
def test_done_and_fmt_leave_a_task_with_a_line_break_character_whole(pt, monkeypatch, capsys, char):
    task = f"before{char}after"
    text = f"# Current\n\n- [-] {task}\n- [ ] other\n\n# Backlog\n\n- [ ] later\n"
    path = _list_bytes(pt, text)
    assert run(pt, monkeypatch, capsys, "fmt")[0] == 0
    assert path.read_bytes().decode("utf-8") == text  # already grouped: nothing may change
    assert run(pt, monkeypatch, capsys, "done", "other")[0] == 0
    assert path.read_bytes().decode("utf-8") == f"# Current\n\n- [-] {task}\n- [x] other\n\n# Backlog\n\n- [ ] later\n"


@pytest.mark.parametrize("trailing", [" ", "　", " "], ids=["nbsp", "ideographic-space", "em-space"])
def test_start_reports_trailing_unicode_whitespace_as_nvim_reads_it(pt, monkeypatch, capsys, trailing):
    # nvim's TASK pattern strips ASCII whitespace only; the text `started:` prints must be the same string
    path = _list_bytes(pt, f"# Current\n\n- [ ] first\n- [ ] dictated{trailing}\n\n# Backlog\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "2")
    assert code == 0 and f"started: dictated{trailing}\n" in out
    assert f"- [-] dictated{trailing}\n" in path.read_bytes().decode("utf-8")


def test_trailing_ascii_whitespace_is_still_stripped(pt, monkeypatch, capsys):
    _list_bytes(pt, "# Current\n\n- [ ] first  \n- [ ] second \t\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "2")
    assert code == 0 and out.startswith("started: second\n")


def test_a_crlf_list_is_still_read_by_lines(pt, monkeypatch, capsys):
    _list_bytes(pt, "# Current\r\n\r\n- [ ] a\r\n- [ ] b\r\n\r\n# Backlog\r\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "b")
    assert code == 0 and out.startswith("started: b\n")
    assert (pt.proj / "TODO.md").read_text().startswith("# Current\n\n- [-] b\n- [ ] a\n")


def test_split_lines_is_the_editors_view_of_the_file(pt):
    assert pt.split_lines("") == []
    assert pt.split_lines("a\n") == ["a"]
    assert pt.split_lines("a\n\n") == ["a", ""]
    assert pt.split_lines("a\nb") == ["a", "b"]
    assert pt.split_lines("a b\x85c\x0cd\ne\r\nf\n") == ["a b\x85c\x0cd", "e", "f"]


def test_an_inbox_task_with_a_line_break_character_is_one_task(pt):
    assert pt.inbox_tasks(pt.split_lines("- [ ] a b\n")) == [("Backlog", "- [ ] a b")]


def test_the_length_limit_counts_a_line_that_holds_a_line_break_character_whole(pt):
    with pytest.raises(pt.TodoError):
        pt.check_line_length("x" * 150 + " " + "y" * 50)  # one 207-character line in the file, not two short ones


# ---- `s.todo session`: the Claude session nvim's ,mta reopens for a task in progress

PROJECT_PROMPT = "Work on this task from TODO.md. It is already started ([-]), so don't start it again:\n\n- [-] {text}"
PERSONAL_PROMPT = (
    "Work on this task from my personal todo list, ~/notes/todo.md. It is already started ([-]), so "
    "don't start it again:\n\n- [-] {text}\n\nThis is the personal list, not a project's TODO.md: ..."
)


def put_transcript(pt, folder, sid, prompt, mtime, cwd=None, before=()):
    """A transcript of a session started in `folder`; `before` are the lines Claude Code writes ahead of the prompt."""
    import json

    path = pt.transcript_folder(folder)
    path.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(line) for line in before]
    lines.append(json.dumps({"type": "user", "cwd": str(cwd or folder), "message": {"role": "user", "content": prompt}}))
    lines.append(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "ok"}}))
    file = path / f"{sid}.jsonl"
    file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(file, (mtime, mtime))
    return file


def put_live(pt, pid, sid, start="Thu Nov 26 18:24:33 2026"):
    import json

    live = pt.HOME / ".claude" / "sessions"
    live.mkdir(parents=True, exist_ok=True)
    (live / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid, "procStart": start}), encoding="utf-8")


def processes(pt, monkeypatch, table):
    """`ps` stand-in: {pid: (start, tty)}; a pid that is not in it is not running."""
    monkeypatch.setattr(pt, "process_start_and_tty", lambda pid: table.get(pid))


def test_the_transcript_folder_name_turns_every_non_alphanumeric_into_a_dash(pt):
    assert pt.transcript_folder("/home/jane.doe/Documents/Projects/Aurelian") == (
        pt.HOME / ".claude/projects/-home-jane-doe-Documents-Projects-Aurelian"
    )


def test_a_session_started_by_mta_is_found_through_its_first_prompt(pt):
    put_transcript(pt, pt.proj, "s-old", PROJECT_PROMPT.format(text="write docs"), 100)
    put_transcript(pt, pt.proj, "s-new", PROJECT_PROMPT.format(text="write docs"), 200)  # e.g. a resumed copy
    put_transcript(pt, pt.proj, "s-other", PROJECT_PROMPT.format(text="refactor loader"), 300)
    put_transcript(pt, pt.proj, "s-plain", "fix the build", 400)
    assert pt.sessions_on_task(pt.proj, "write docs") == ["s-new", "s-old"]  # newest transcript first


def test_the_personal_lists_prompt_counts_too(pt):
    notes = pt.HOME / "notes"
    notes.mkdir()
    put_transcript(pt, notes, "p1", PERSONAL_PROMPT.format(text="buy a router"), 100)
    assert pt.sessions_on_task(notes, "buy a router") == ["p1"]
    assert pt.sessions_on_task(notes, "buy a router now") == []  # the whole line, not a piece of it


def test_a_binding_finds_a_session_that_was_not_started_by_mta(pt):
    put_transcript(pt, pt.proj, "plain", "let us do some work", 100)
    pt.write_binding("plain", "write docs")  # `s.todo start write docs` inside a plain `claude`
    assert pt.sessions_on_task(pt.proj, "write docs") == ["plain"]


def test_a_session_that_moved_on_to_another_task_is_not_on_the_first_one(pt):
    put_transcript(pt, pt.proj, "moved", PROJECT_PROMPT.format(text="write docs"), 100)
    pt.write_binding("moved", "refactor loader")  # the last task a session settled on wins
    assert pt.sessions_on_task(pt.proj, "write docs") == []
    assert pt.sessions_on_task(pt.proj, "refactor loader") == ["moved"]


def test_a_transcript_from_another_folder_with_the_same_dashed_name_is_skipped(pt):
    put_transcript(pt, pt.proj, "elsewhere", PROJECT_PROMPT.format(text="write docs"), 100, cwd=pt.HOME / "other.place")
    assert pt.sessions_on_task(pt.proj, "write docs") == []


def test_a_pasted_task_line_in_a_later_prompt_does_not_make_a_session_the_tasks(pt):
    put_transcript(pt, pt.proj, "later", "look at this:\n- [-] write docs", 100)
    assert pt.sessions_on_task(pt.proj, "write docs") == []


def test_the_first_prompt_is_found_past_huge_lines_and_flagged_ones(pt):
    before = [
        {"type": "attachment", "attachment": {"content": "x" * 300_000}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "<caveat>"}},
        {"type": "user", "isSidechain": True, "message": {"role": "user", "content": "subagent"}},
    ]
    file = put_transcript(pt, pt.proj, "s", PROJECT_PROMPT.format(text="write docs"), 100, before=before)
    cwd, text = pt.first_prompt(file)
    assert cwd == str(pt.proj) and text.startswith("Work on this task from TODO.md")


def test_a_prompt_made_of_content_blocks_is_read(pt):
    put_transcript(pt, pt.proj, "s", [{"type": "text", "text": PROJECT_PROMPT.format(text="write docs")}], 100)
    assert pt.sessions_on_task(pt.proj, "write docs") == ["s"]


def test_a_missing_or_empty_transcript_folder_gives_no_session(pt):
    assert pt.sessions_on_task(pt.proj, "write docs") == []
    (pt.transcript_folder(pt.proj)).mkdir(parents=True)
    (pt.transcript_folder(pt.proj) / "empty.jsonl").write_text("")
    assert pt.sessions_on_task(pt.proj, "write docs") == []


def test_a_session_is_live_only_while_its_process_is(pt, monkeypatch):
    put_live(pt, 111, "s1")
    processes(pt, monkeypatch, {})  # the process is gone: a file it left behind
    assert pt.live_session("s1") is None
    processes(pt, monkeypatch, {111: ("Fri Nov 27 09:00:00 2026", "ttys001")})  # the pid was reused
    assert pt.live_session("s1") is None
    processes(pt, monkeypatch, {111: ("Thu Nov 26 18:24:33 2026", "ttys001")})
    assert pt.live_session("s1") == {"pid": 111, "tty": "/dev/ttys001"}
    assert pt.live_session("another") is None


def test_a_live_session_without_a_terminal_has_an_empty_tty(pt, monkeypatch):
    put_live(pt, 111, "s1")
    processes(pt, monkeypatch, {111: ("Thu Nov 26 18:24:33 2026", "??")})
    assert pt.live_session("s1") == {"pid": 111, "tty": ""}


def test_the_start_time_is_compared_after_whitespace_is_normalized(pt, monkeypatch):
    put_live(pt, 111, "s1", start="Thu Nov  5 08:00:00 2026")  # a one-digit day: ps pads it, split() does not care
    processes(pt, monkeypatch, {111: ("Thu Nov 5 08:00:00 2026", "ttys001")})
    assert pt.live_session("s1") == {"pid": 111, "tty": "/dev/ttys001"}


def test_ps_is_asked_in_the_c_locale(pt, monkeypatch):
    seen = {}

    def fake(cmd, **kwargs):
        seen.update(cmd=cmd, env=kwargs.get("env"))
        return type("R", (), {"stdout": "Thu Nov 26 18:24:33 2026 ttys019\n"})()

    monkeypatch.setattr(pt.subprocess, "run", fake)
    assert pt.process_start_and_tty(7) == ("Thu Nov 26 18:24:33 2026", "ttys019")
    assert seen["env"]["LC_ALL"] == "C" and seen["cmd"][:2] == ["ps", "-o"]  # "Thu 26 Nov ..." in the user's locale


def test_cli_session_prints_nothing_when_there_is_no_session(pt, monkeypatch, capsys):
    code, out, _ = run(pt, monkeypatch, capsys, "session", "--dir", str(pt.proj), "write docs")
    assert code == 0 and out == ""


def test_cli_session_names_the_newest_closed_session(pt, monkeypatch, capsys):
    import json

    put_transcript(pt, pt.proj, "s-old", PROJECT_PROMPT.format(text="write docs"), 100)
    put_transcript(pt, pt.proj, "s-new", PROJECT_PROMPT.format(text="write docs"), 200)
    processes(pt, monkeypatch, {})
    code, out, _ = run(pt, monkeypatch, capsys, "session", "--dir", str(pt.proj), "--", "write docs")
    assert code == 0 and json.loads(out) == {"id": "s-new", "pid": None, "tty": None}


def test_cli_session_puts_a_running_session_before_a_newer_closed_one(pt, monkeypatch, capsys):
    import json

    put_transcript(pt, pt.proj, "s-open", PROJECT_PROMPT.format(text="write docs"), 100)
    put_transcript(pt, pt.proj, "s-closed", PROJECT_PROMPT.format(text="write docs"), 200)
    put_live(pt, 111, "s-open")
    processes(pt, monkeypatch, {111: ("Thu Nov 26 18:24:33 2026", "ttys004")})
    code, out, _ = run(pt, monkeypatch, capsys, "session", "--dir", str(pt.proj), "write docs")
    assert json.loads(out) == {"id": "s-open", "pid": 111, "tty": "/dev/ttys004"}  # never resume what is open


def test_cli_session_needs_no_todo_file(pt, monkeypatch, capsys, tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    put_transcript(pt, folder, "p1", PERSONAL_PROMPT.format(text="buy a router"), 100)
    code, out, _ = run(pt, monkeypatch, capsys, "session", "--dir", str(folder), "buy a router", cwd=tmp_path)
    assert code == 0 and '"id": "p1"' in out


# ---- claude: nvim's ,mtA from a terminal (TodoNauta ADR-058)

CLAUDE_EXE = "/fake/bin/claude"


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture()
def launch(pt, monkeypatch):
    """A terminal on stdin and `claude` on PATH; `os.execv` records (exe, argv, cwd) instead of replacing the test."""
    calls = []
    monkeypatch.setattr(pt.sys, "stdin", FakeTTY())
    monkeypatch.setattr(pt.shutil, "which", lambda name: CLAUDE_EXE if name == "claude" else None)
    monkeypatch.setattr(pt.os, "execv", lambda exe, argv: calls.append((exe, argv, Path.cwd().resolve())))
    return calls


def test_claude_prompt_is_mtas_and_the_hook_reads_its_task_back(pt):
    prompt = pt.claude_prompt("write docs")
    assert prompt == PROJECT_PROMPT.format(text="write docs")  # todo_claude.lua `M.prompt`
    assert pt.prompt_task(prompt) == "write docs" and pt.prompt_names_task(prompt, "write docs")


def test_claude_starts_the_first_new_task_and_runs_claude_in_the_lists_folder(pt, monkeypatch, capsys, launch):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "claude", cwd=pt.proj / "sub")
    assert code == 0 and out == "started: write docs\n"
    assert path.read_text().startswith("# Current\n\n- [-] write docs\n")
    assert launch == [(CLAUDE_EXE, [CLAUDE_EXE, PROJECT_PROMPT.format(text="write docs")], pt.proj.resolve())]


def test_claude_takes_a_number_or_a_piece_of_text(pt, monkeypatch, capsys, launch):
    write_todo(pt)
    assert run(pt, monkeypatch, capsys, "claude", "2")[1] == "started: fix bug PROJ-12!!: in parser\n"
    assert run(pt, monkeypatch, capsys, "claude", "later")[1] == "started: later one\n"
    assert [argv[1] for _, argv, _ in launch] == [
        PROJECT_PROMPT.format(text="fix bug PROJ-12!!: in parser"),
        PROJECT_PROMPT.format(text="later one"),
    ]


def test_claude_binds_nothing_to_the_callers_session(pt, monkeypatch, capsys, launch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "caller")
    write_todo(pt)
    run(pt, monkeypatch, capsys, "claude")
    assert pt.read_bindings("caller")[0] == []  # the new session binds itself from its first prompt


def test_claude_refuses_without_a_terminal_and_writes_nothing(pt, monkeypatch, capsys, launch):
    monkeypatch.setattr(pt.sys, "stdin", io.StringIO())
    path = write_todo(pt)
    code, _, err = run(pt, monkeypatch, capsys, "claude")
    assert code == 1 and "needs a terminal" in err
    assert path.read_text() == SAMPLE and launch == []


def test_claude_refuses_without_claude_on_path_and_writes_nothing(pt, monkeypatch, capsys, launch):
    monkeypatch.setattr(pt.shutil, "which", lambda name: None)
    path = write_todo(pt)
    code, _, err = run(pt, monkeypatch, capsys, "claude")
    assert code == 1 and "not on PATH" in err
    assert path.read_text() == SAMPLE and launch == []


def test_claude_resumes_the_closed_session_of_a_task_in_progress(pt, monkeypatch, capsys, launch):
    path = write_todo(pt)
    put_transcript(pt, pt.proj, "s-closed", PROJECT_PROMPT.format(text="refactor loader"), 100)
    processes(pt, monkeypatch, {})
    code, out, _ = run(pt, monkeypatch, capsys, "claude", "refactor")
    assert code == 0 and out == "resuming s-closed: refactor loader\n"
    assert path.read_text() == SAMPLE  # nothing to start
    assert launch == [(CLAUDE_EXE, [CLAUDE_EXE, "--resume", "s-closed"], pt.proj.resolve())]


def test_claude_resumes_the_session_of_a_blocked_task(pt, monkeypatch, capsys, launch):
    path = write_todo(pt, "# Current\n\n- [b] stuck task\n\n# Backlog\n")
    put_transcript(pt, pt.proj, "s-gone", PROJECT_PROMPT.format(text="stuck task"), 100)
    processes(pt, monkeypatch, {})
    code, out, _ = run(pt, monkeypatch, capsys, "claude", "stuck")
    assert code == 0 and launch[0][1] == [CLAUDE_EXE, "--resume", "s-gone"]
    assert "- [b] stuck task" in path.read_text()  # the resumed session's SessionStart takes it back to [-]


def test_claude_refuses_a_task_whose_session_is_running(pt, monkeypatch, capsys, launch):
    path = write_todo(pt)
    put_transcript(pt, pt.proj, "s-open", PROJECT_PROMPT.format(text="refactor loader"), 100)
    put_live(pt, 111, "s-open")
    processes(pt, monkeypatch, {111: ("Thu Nov 26 18:24:33 2026", "ttys004")})
    code, _, err = run(pt, monkeypatch, capsys, "claude", "refactor")
    assert code == 1 and "running session (pid 111, /dev/ttys004)" in err
    assert path.read_text() == SAMPLE and launch == []


def test_claude_starts_a_new_session_on_a_task_in_progress_that_has_none(pt, monkeypatch, capsys, launch):
    write_todo(pt)
    processes(pt, monkeypatch, {})
    code, out, _ = run(pt, monkeypatch, capsys, "claude", "refactor")
    assert code == 0 and out == "started: refactor loader\n"
    assert launch[0][1] == [CLAUDE_EXE, PROJECT_PROMPT.format(text="refactor loader")]


# ---- [b] blocked: a session closed while its task was still [-]

BLOCKED_LIST = """\
# Current

- [-] first task
- [b] stuck task
- [ ] waiting
- [-] second task

# Backlog

- [ ] later one
- [x] shipped
"""


def own(pt, sid, text):
    """`s1` started `text` itself, as `s.todo start` or `,mta`'s first prompt does."""
    pt.write_binding(sid, text, own=True)


def todo_text(pt):
    return (pt.proj / "TODO.md").read_text(encoding="utf-8")


def end_event(sid="s1", reason="prompt_input_exit", **extra):
    return event("SessionEnd", session_id=sid, reason=reason, **extra)


def test_a_blocked_task_is_parsed_but_has_no_number(pt):
    tasks = pt.parse(lines_of(BLOCKED_LIST))
    assert [t.status for t in tasks] == ["-", "b", " ", "-", " ", "x"]
    numbered = [t.text for t in pt.open_tasks(tasks)]
    assert numbered == ["first task", "waiting", "second task", "later one"]  # nvim counts [ ] and [-] only
    assert pt.select(tasks, "3").text == "second task"
    with pytest.raises(pt.TodoError, match="no open task 5"):
        pt.select(tasks, "5")


def test_a_piece_of_text_selects_a_blocked_task(pt):
    tasks = pt.parse(lines_of(BLOCKED_LIST))
    assert pt.select(tasks, "STUCK").status == "b"
    with pytest.raises(pt.TodoError, match="matches 3 tasks"):
        pt.select(tasks, "task")  # the blocked one is a candidate beside the two in progress


def test_the_head_counts_and_lists_blocked_tasks_without_a_number(pt):
    head = pt.render_head(pt.parse(lines_of(BLOCKED_LIST)), 5, "proj")
    assert head.splitlines() == [
        "proj: 2 in progress · 1 blocked · 2 open · 1 done",
        "  1. [-] first task",
        "  3. [-] second task",
        "  -. [b] stuck task",
        "  2. [ ] waiting",
        "  4. [ ] later one",
    ]


def test_a_head_with_no_blocked_task_reads_as_before(pt):
    assert "blocked" not in pt.render_head(pt.parse(lines_of(SAMPLE)), 5, "proj")


def test_a_list_with_only_a_blocked_task_is_not_nothing_open(pt):
    head = pt.render_head(pt.parse(lines_of("# Current\n\n- [b] stuck\n")), 5, "proj")
    assert "nothing open" not in head and "-. [b] stuck" in head


def test_cli_list_shows_blocked_tasks_unnumbered(pt, monkeypatch, capsys):
    write_todo(pt, BLOCKED_LIST)
    _, out, _ = run(pt, monkeypatch, capsys, "list")
    assert out.splitlines() == [
        "  1. [-] first task",
        "   - [b] stuck task",
        "  2. [ ] waiting",
        "  3. [-] second task",
        "  4. [ ] later one  (Backlog)",
    ]
    _, everything, _ = run(pt, monkeypatch, capsys, "list", "--all")
    assert "[x] shipped" in everything and "   - [b] stuck task" in everything


def test_start_takes_a_blocked_task_up_again_by_its_text(pt, monkeypatch, capsys):
    write_todo(pt, BLOCKED_LIST)
    code, out, _ = run(pt, monkeypatch, capsys, "start", "stuck")
    assert code == 0 and "started: stuck task" in out
    tasks = pt.parse(lines_of(todo_text(pt)))
    assert [(t.status, t.text) for t in tasks[:2]] == [("-", "stuck task"), ("-", "first task")]  # top of Current, as any start


def test_start_with_a_number_never_lands_on_a_blocked_task(pt, monkeypatch, capsys):
    write_todo(pt, BLOCKED_LIST)
    _, out, _ = run(pt, monkeypatch, capsys, "start", "2")
    assert "started: waiting" in out  # number 2 is the [ ] task nvim shows as 2, not the [b] one above it


def test_done_finishes_a_blocked_task(pt, monkeypatch, capsys):
    write_todo(pt, BLOCKED_LIST)
    code, out, _ = run(pt, monkeypatch, capsys, "done", "stuck")
    assert code == 0 and "done: stuck task" in out
    assert "- [x] stuck task" in todo_text(pt)


def test_fmt_groups_blocked_after_in_progress_and_before_open(pt):
    out = pt.do_fmt(lines_of(BLOCKED_LIST))
    assert [t.status for t in pt.parse(out) if t.section == "Current"] == ["-", "-", "b", " "]


def test_prune_leaves_blocked_tasks_alone(pt):
    lines = lines_of(BLOCKED_LIST)
    gone = pt.do_prune(lines)
    assert [t.text for t in gone] == ["shipped"] and "- [b] stuck task" in lines


def test_a_new_task_goes_after_the_blocked_ones(pt):
    lines = lines_of("# Current\n\n- [-] a\n- [b] b\n\n# Backlog\n")
    pt.do_add(lines, "fresh", current=True)
    assert [t.text for t in pt.parse(lines)] == ["a", "b", "fresh"]


def test_the_inbox_does_not_add_a_text_that_is_blocked(pt):
    path = write_todo(pt, BLOCKED_LIST)
    pt.drop_in_inbox(path, "stuck task")
    lines = lines_of(BLOCKED_LIST)
    added, taken = pt.merge_inbox(path, lines)
    assert added == 0 and len(taken) == 1  # merged (consumed) but not duplicated


# -- the binding and who owns it


def test_a_binding_file_from_before_has_no_owner(pt):
    path = pt.task_file("old")
    path.parent.mkdir(parents=True)
    path.write_text("some task\n", encoding="utf-8")
    assert pt.read_binding_file("old") == ("some task", False)
    assert pt.read_binding("old") == "some task"


def test_an_owned_binding_reads_back_as_the_task_text_alone(pt):
    pt.write_binding("s1", "a: b", own=True)
    assert pt.read_binding("s1") == "a: b"
    assert pt.read_binding_file("s1") == ("a: b", True)
    assert pt.task_file("s1").read_text(encoding="utf-8") == "a: b\nown\n"


def test_binding_the_same_task_again_keeps_the_owner_and_a_new_task_drops_it(pt):
    pt.write_binding("s1", "x", own=True)
    pt.write_binding("s1", "x")  # every later prompt does this
    assert pt.read_binding_file("s1") == ("x", True)
    pt.write_binding("s1", "y")  # the session moved to another task it did not start
    assert pt.read_binding_file("s1") == ("y", False)
    pt.write_binding("s1", "y", own=True)  # and starting it makes it its own
    assert pt.read_binding_file("s1") == ("y", True)


def test_start_inside_a_claude_session_makes_it_the_owner(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run(pt, monkeypatch, capsys, "start", "waiting")
    assert pt.read_binding_file("s1") == ("waiting", True)


def test_start_keeps_the_tasks_the_session_was_started_on_and_closing_blocks_them_all(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")  # what a visual `,mta` started
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run(pt, monkeypatch, capsys, "start", "waiting")
    assert pt.read_bindings("s1") == (["waiting", "first task", "second task"], True)  # the one started now is the primary
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert tasks_in(todo_text(pt)) == ["- [b] waiting", "- [b] first task", "- [b] second task", "- [-] third task: with a colon", "- [-] fourth task", "- [ ] later one"]


def test_start_keeps_only_the_owned_tasks_still_in_progress(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    run(pt, monkeypatch, capsys, "done", "first task")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run(pt, monkeypatch, capsys, "start", "waiting")
    assert pt.read_bindings("s1") == (["waiting", "second task"], True)  # the finished one left the binding


def test_start_never_keeps_a_task_the_session_only_guessed(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    pt.write_binding("s1", "first task")  # what the hooks work out from the title or the only [-] task
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run(pt, monkeypatch, capsys, "start", "waiting")
    assert pt.read_bindings("s1") == (["waiting"], True)


def test_start_only_drops_the_tasks_it_put_back_from_the_binding(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run(pt, monkeypatch, capsys, "start", "--only", "waiting")
    assert pt.read_bindings("s1") == (["waiting"], True)  # [ ] again: closing the session must not block them
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert tasks_in(todo_text(pt))[0] == "- [b] waiting"


def test_the_mta_first_prompt_makes_the_session_the_owner_and_later_prompts_keep_it(pt):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, prompt=START_PROMPT.format("second task")))
    assert pt.read_binding_file("s1") == ("second task", True)
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_title="▸ second task", prompt="go on"))
    assert pt.read_binding_file("s1") == ("second task", True)


def test_a_binding_guessed_from_the_only_task_in_progress_is_not_owned(pt):
    write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))
    assert pt.read_binding_file("s1") == ("refactor loader", False)
    pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ refactor loader", prompt="hello"))
    assert pt.read_binding_file("s1") == ("refactor loader", False)


# -- SessionEnd


def test_closing_a_session_blocks_the_task_it_owns_and_nothing_else(pt):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "second task")
    assert pt.handle_hook(end_event(cwd=str(pt.proj))) is None
    assert todo_text(pt) == FOUR_DOING.replace("- [-] second task", "- [b] second task")
    assert "marked [b]" in pt.LOG_PATH.read_text()


@pytest.mark.parametrize("reason", ["prompt_input_exit", "logout", "resume", "other"])
def test_every_way_of_closing_but_clear_blocks(pt, reason):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(reason=reason, cwd=str(pt.proj)))
    assert "- [b] refactor loader" in todo_text(pt)


def test_clear_does_not_block(pt):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(reason="clear", cwd=str(pt.proj)))
    assert todo_text(pt) == SAMPLE


# -- /clear: the new session id inherits ownership of the task, so closing it blocks the task


def clear_then_start(pt, monkeypatch, old="s1", new="s2", pid="4242", **extra):
    """What Claude Code does on /clear: SessionEnd(clear) for `old`, then SessionStart(clear) for `new`, one process."""
    monkeypatch.setenv("CLAUDE_PID", pid)
    pt.handle_hook(end_event(sid=old, reason="clear", cwd=str(pt.proj)))
    return pt.handle_hook(event("SessionStart", session_id=new, cwd=str(pt.proj), source="clear", **extra))


def test_a_cleared_session_owns_the_task_and_closing_it_blocks_the_task(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    clear_then_start(pt, monkeypatch)
    assert todo_text(pt) == SAMPLE  # the clear itself changes nothing
    assert pt.read_binding_file("s2") == ("refactor loader", True)
    pt.handle_hook(end_event(sid="s2", cwd=str(pt.proj)))
    assert "- [b] refactor loader" in todo_text(pt)
    assert "handed over" in pt.LOG_PATH.read_text()


def test_the_binding_survives_the_first_prompt_after_the_clear(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    clear_then_start(pt, monkeypatch)
    # the kept title makes the prompt hook re-bind the same task by a guess: ownership stays
    pt.handle_hook(event("UserPromptSubmit", session_id="s2", cwd=str(pt.proj), session_title="▸ refactor loader", prompt="go on"))
    assert pt.read_binding_file("s2") == ("refactor loader", True)


def test_two_clears_in_a_row_hand_the_task_on_each_time(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    clear_then_start(pt, monkeypatch, old="s1", new="s2")
    clear_then_start(pt, monkeypatch, old="s2", new="s3")
    assert pt.read_binding_file("s3") == ("refactor loader", True)


def test_a_cleared_session_that_moved_to_another_task_hands_over_that_one(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "first task")
    pt.write_binding("s1", "second task", own=True)  # started it later with `s.todo start`
    clear_then_start(pt, monkeypatch)
    assert pt.read_binding_file("s2") == ("second task", True)


def test_a_binding_the_session_only_guessed_is_not_handed_over(pt, monkeypatch):
    write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))  # guessed from the only [-] task
    clear_then_start(pt, monkeypatch)
    assert pt.read_binding_file("s2") == ("", False)
    assert not pt.handoff_file(4242).exists()
    pt.handle_hook(end_event(sid="s2", cwd=str(pt.proj)))
    assert todo_text(pt) == SAMPLE


def test_a_session_with_no_binding_hands_nothing_over(pt, monkeypatch):
    write_todo(pt)
    clear_then_start(pt, monkeypatch)
    assert pt.read_binding_file("s2") == ("", False)
    assert not (pt.STATE_DIR / "handoff").exists()


def test_a_handover_is_for_the_process_that_left_it(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.handle_hook(end_event(reason="clear", cwd=str(pt.proj)))
    monkeypatch.setenv("CLAUDE_PID", "5151")  # another Claude's /clear in the same folder, at the same moment
    pt.handle_hook(event("SessionStart", session_id="other", cwd=str(pt.proj), source="clear"))
    assert pt.read_binding_file("other") == ("", False)
    assert pt.handoff_file(4242).exists()  # still waiting for its own
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.handle_hook(event("SessionStart", session_id="s2", cwd=str(pt.proj), source="clear"))
    assert pt.read_binding_file("s2") == ("refactor loader", True)
    assert not pt.handoff_file(4242).exists()  # taken once


def test_a_stale_handover_is_dropped_not_taken(pt, monkeypatch):
    import os

    write_todo(pt)
    own(pt, "s1", "refactor loader")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.handle_hook(end_event(reason="clear", cwd=str(pt.proj)))
    old = pt.time.time() - pt.HANDOVER_TTL - 5  # left by a crash, the pid reused since
    os.utime(pt.handoff_file(4242), (old, old))
    pt.handle_hook(event("SessionStart", session_id="s2", cwd=str(pt.proj), source="clear"))
    assert pt.read_binding_file("s2") == ("", False)
    assert not pt.handoff_file(4242).exists()


def test_without_claude_pid_nothing_is_handed_over(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(reason="clear", cwd=str(pt.proj)))  # fixture: no CLAUDE_PID
    pt.handle_hook(event("SessionStart", session_id="s2", cwd=str(pt.proj), source="clear"))
    assert pt.read_binding_file("s2") == ("", False)
    assert not (pt.STATE_DIR / "handoff").exists()


def test_a_cleared_session_that_already_has_a_binding_keeps_it(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "first task")
    pt.write_binding("s2", "second task")
    clear_then_start(pt, monkeypatch)
    assert pt.read_binding_file("s2") == ("second task", False)


def test_a_session_start_other_than_clear_does_not_take_a_handover(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.handle_hook(end_event(reason="clear", cwd=str(pt.proj)))
    pt.handle_hook(event("SessionStart", session_id="s2", cwd=str(pt.proj), source="startup"))
    assert pt.read_binding_file("s2")[1] is False
    assert pt.handoff_file(4242).exists()


def test_the_handover_file_is_pruned_with_the_other_state(pt, monkeypatch):
    import os

    own(pt, "s1", "refactor loader")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.hand_over("s1")
    old = pt.time.time() - (pt.STATE_TTL_DAYS + 1) * 86400
    os.utime(pt.handoff_file(4242), (old, old))
    pt.prune_state()
    assert not pt.handoff_file(4242).exists()


def test_a_session_that_only_guessed_its_task_blocks_nothing(pt):
    write_todo(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))  # bound by the "only [-] task" fallback
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == SAMPLE


def test_a_session_with_no_binding_blocks_nothing(pt):
    write_todo(pt)
    pt.handle_hook(end_event(sid="stranger", cwd=str(pt.proj)))
    assert todo_text(pt) == SAMPLE


@pytest.mark.parametrize("status", ["x", "f", "b"])
def test_a_task_that_is_no_longer_in_progress_is_not_touched_and_the_file_is_not_rewritten(pt, status):
    messy = f"# Current\n\n\n\n- [{status}] refactor loader\n\n\n# Backlog\n"  # `tidy` would squeeze the blank lines
    write_todo(pt, messy)
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == messy


def test_a_task_edited_while_the_session_ran_is_not_matched(pt):
    write_todo(pt, "# Current\n\n- [-] refactor the loader\n")
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [-] refactor the loader" in todo_text(pt)


def test_another_running_session_on_the_same_task_keeps_it_in_progress(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    own(pt, "s2", "refactor loader")
    put_live(pt, 222, "s2")
    processes(pt, monkeypatch, {222: ("Thu Nov 26 18:24:33 2026", "ttys002")})
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == SAMPLE
    processes(pt, monkeypatch, {})  # s2 is gone too: now the last one out blocks
    pt.handle_hook(end_event(sid="s2", cwd=str(pt.proj)))
    assert "- [b] refactor loader" in todo_text(pt)


def test_a_session_that_is_not_running_does_not_hold_the_task(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    own(pt, "gone", "refactor loader")
    put_live(pt, 333, "gone")
    processes(pt, monkeypatch, {})  # the registry file is left over, the process is dead
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] refactor loader" in todo_text(pt)


def test_a_running_session_on_another_task_does_not_hold_this_one(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "first task")
    own(pt, "s2", "second task")
    put_live(pt, 222, "s2")
    processes(pt, monkeypatch, {222: ("Thu Nov 26 18:24:33 2026", "ttys002")})
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] first task" in todo_text(pt) and "- [-] second task" in todo_text(pt)


def test_the_session_end_finds_the_list_from_a_subfolder_and_ignores_a_folder_with_none(pt, tmp_path):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(cwd=str(tmp_path)))  # no TODO.md up from there (HOME is never a project)
    assert todo_text(pt) == SAMPLE
    pt.handle_hook(end_event(cwd=str(pt.proj / "sub")))
    assert "- [b] refactor loader" in todo_text(pt)


def test_the_session_end_hook_is_silent_even_when_it_merges_the_inbox(pt, capsys):
    path = write_todo(pt)
    pt.drop_in_inbox(path, "queued by a script")
    own(pt, "s1", "refactor loader")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert capsys.readouterr().out == ""  # a hook's stdout is its answer
    text = todo_text(pt)
    assert "- [b] refactor loader" in text and "queued by a script" in text


def test_ptodo_off_and_subagents_block_nothing(pt, monkeypatch):
    write_todo(pt)
    own(pt, "s1", "refactor loader")
    monkeypatch.setenv("PTODO", "off")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    monkeypatch.delenv("PTODO")
    pt.handle_hook(end_event(cwd=str(pt.proj), agent_id="sub1"))
    assert todo_text(pt) == SAMPLE


def test_the_hook_command_blocks_on_a_real_session_end_payload_and_prints_nothing(pt, monkeypatch, capsys):
    import io
    import json

    write_todo(pt)
    own(pt, "s1", "refactor loader")
    payload = {
        "session_id": "s1", "transcript_path": "/x.jsonl", "cwd": str(pt.proj), "hook_event_name": "SessionEnd",
        "reason": "prompt_input_exit",
    }  # fmt: skip
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert pt.cmd_hook(None) == 0
    assert capsys.readouterr().out == "" and "- [b] refactor loader" in todo_text(pt)


# -- a resume takes a blocked task up again


def test_resuming_the_session_that_owns_a_blocked_task_puts_it_back_in_progress(pt):
    write_todo(pt, "# Current\n\n- [-] other\n- [b] stuck task\n\n# Backlog\n- [ ] later\n")
    own(pt, "s1", "stuck task")
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))["hookSpecificOutput"]
    assert todo_text(pt) == "# Current\n\n- [-] stuck task\n- [-] other\n\n# Backlog\n\n- [ ] later\n"
    assert "blocked" not in out["additionalContext"]  # the head the resumed session reads already says [-]
    assert out["sessionTitle"] == "▸ stuck task"


def test_resuming_a_session_that_does_not_own_the_blocked_task_leaves_it(pt):
    write_todo(pt, BLOCKED_LIST)
    pt.write_binding("s1", "stuck task")  # not its own
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert todo_text(pt) == BLOCKED_LIST


@pytest.mark.parametrize("source", ["startup", "fork", "clear", "compact"])
def test_only_a_resume_unblocks(pt, source):
    write_todo(pt, BLOCKED_LIST)
    own(pt, "s1", "stuck task")
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source=source))
    assert todo_text(pt) == BLOCKED_LIST


def test_a_task_another_session_took_up_meanwhile_is_left_as_it_is_on_resume(pt):
    write_todo(pt, "# Current\n\n- [-] stuck task\n- [ ] x\n")  # started again by someone else: [-] already
    own(pt, "s1", "stuck task")
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert todo_text(pt) == "# Current\n\n- [-] stuck task\n- [ ] x\n"


def test_close_resume_close_round_trip(pt):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "third task: with a colon")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] third task: with a colon" in todo_text(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert pt.parse(lines_of(todo_text(pt)))[0].status == "-"  # at the top of Current again
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] third task: with a colon" in todo_text(pt)


def test_an_exact_text_wins_over_a_longer_task_that_contains_it(pt):
    tasks = pt.parse(lines_of("# Current\n\n- [b] fix a\n- [ ] fix ab\n"))
    assert pt.select(tasks, "fix a").status == "b"  # nvim starts a blocked task by its whole text
    assert pt.select(tasks, "fix ab").status == " "
    with pytest.raises(pt.TodoError, match="matches 2 tasks"):
        pt.select(tasks, "FIX A")  # only the exact spelling breaks the tie; a piece of text stays ambiguous


def test_start_takes_a_blocked_task_by_its_whole_text_after_a_double_dash(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [b] - leading dash: x\n- [ ] other\n")
    code, out, _ = run(pt, monkeypatch, capsys, "start", "--", "- leading dash: x")
    assert code == 0 and "started: - leading dash: x" in out


# ---- [m] moved: a stub Claude leaves when it hands a task to another list or session, or finds a duplicate

MOVED_LIST = """\
# Current

- [-] first task
- [m] handed over
- [ ] waiting
- [x] shipped

# Backlog

- [ ] later one
- [m] a duplicate
"""


def test_a_moved_task_is_parsed_but_has_no_number_and_nothing_selects_it(pt):
    tasks = pt.parse(lines_of(MOVED_LIST))
    assert [t.status for t in tasks] == ["-", "m", " ", "x", " ", "m"]
    assert [t.text for t in pt.open_tasks(tasks)] == ["first task", "waiting", "later one"]  # nvim counts [ ] and [-] only
    assert pt.select(tasks, "3").text == "later one"
    for selector in ("handed over", "duplicate"):
        with pytest.raises(pt.TodoError, match="no open task matches"):
            pt.select(tasks, selector)


def test_the_head_ignores_moved_tasks_even_as_done(pt):
    head = pt.render_head(pt.parse(lines_of(MOVED_LIST)), 5, "proj")
    assert head.splitlines()[0] == "proj: 1 in progress · 2 open · 1 done"  # [x] is the one done; a handoff is not work done
    assert "handed over" not in head and "duplicate" not in head and "blocked" not in head


def test_the_hook_head_ignores_moved_tasks(pt):
    write_todo(pt, MOVED_LIST)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))["hookSpecificOutput"]
    assert "handed over" not in out["additionalContext"] and "1 in progress · 2 open · 1 done" in out["additionalContext"]


def test_cli_list_shows_moved_tasks_only_with_all(pt, monkeypatch, capsys):
    write_todo(pt, MOVED_LIST)
    assert "[m]" not in run(pt, monkeypatch, capsys, "list")[1]
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "   - [m] handed over" in out and "   - [m] a duplicate  (Backlog)" in out
    as_terminal(monkeypatch)
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "\x1b[36m   - [m]\x1b[0m \x1b[2mhanded over\x1b[0m\n" in out  # cyan mark, faded text: apart from green done and red dropped


def test_fmt_sinks_moved_tasks_with_the_finished_ones_and_keeps_the_section(pt):
    out = pt.do_fmt(lines_of(MOVED_LIST))
    assert [t.status for t in pt.parse(out) if t.section == "Current"] == ["-", " ", "m", "x"]
    assert [t.status for t in pt.parse(out) if t.section == "Backlog"] == [" ", "m"]


def test_prune_removes_moved_tasks(pt):
    lines = lines_of(MOVED_LIST)
    gone = pt.do_prune(lines)
    assert [(t.status, t.text) for t in gone] == [("m", "handed over"), ("x", "shipped"), ("m", "a duplicate")]
    assert tasks_in("\n".join(lines)) == ["- [-] first task", "- [ ] waiting", "- [ ] later one"]


def test_cli_prune_names_moved_tasks_and_dry_run_lists_them(pt, monkeypatch, capsys):
    path = write_todo(pt, MOVED_LIST)
    out = run(pt, monkeypatch, capsys, "prune", "--dry-run")[1]
    assert "would remove [m]: handed over" in out and "would remove [m]: a duplicate" in out
    assert path.read_text() == MOVED_LIST
    code, out, _ = run(pt, monkeypatch, capsys, "prune")
    assert code == 0 and out.strip() == "pruned 3 done, dropped or moved task(s): handed over | shipped | a duplicate"


def test_a_new_task_goes_above_the_moved_ones(pt):
    lines = lines_of("# Current\n\n- [-] a\n- [m] gone\n- [x] shipped\n\n# Backlog\n")
    pt.do_add(lines, "fresh", current=True)
    assert [t.text for t in pt.parse(lines)] == ["a", "fresh", "gone", "shipped"]


def test_the_inbox_adds_a_text_that_was_moved_away_and_comes_back(pt):
    path = write_todo(pt, MOVED_LIST)
    pt.drop_in_inbox(path, "handed over")
    lines = lines_of(MOVED_LIST)
    added, taken = pt.merge_inbox(path, lines)
    assert added == 1 and len(taken) == 1  # the stub is not "the task, still open"
    assert [t.status for t in pt.parse(lines) if t.text == "handed over"] == ["m", " "]  # the stub in Current, the returned task in Backlog


def test_cli_moved_marks_the_task_sinks_it_and_echoes_where_it_went_without_writing_it(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "moved", "write docs", "--to", "Harbor: TODO.md")
    assert code == 0 and out.startswith("moved: write docs (to Harbor: TODO.md)\n")
    text = path.read_text()
    assert "- [m] write docs\n" in text and "moved to" not in text and "Harbor: TODO.md" not in text
    current = tasks_in(text.split("# Backlog")[0])
    assert current == ["- [x] shipped thing", "- [ ] fix bug PROJ-12!!: in parser", "- [-] refactor loader", "- [m] write docs"]  # bottom of its paragraph, as done
    assert "write docs" not in run(pt, monkeypatch, capsys, "head")[1]  # off the head


def test_cli_moved_without_to_leaves_no_note_and_takes_the_task_in_progress_by_default(pt, monkeypatch, capsys):
    path = write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "moved")
    assert code == 0 and out.startswith("moved: refactor loader\n")
    assert "- [m] refactor loader\n" in path.read_text() and "moved to" not in path.read_text()


def test_cli_moved_echoes_where_on_one_line(pt, monkeypatch, capsys):
    path = write_todo(pt)
    _, out, _ = run(pt, monkeypatch, capsys, "moved", "later one", "--to", "  the other\n   list \n")
    assert out.startswith("moved: later one (to the other list)\n")
    assert "- [m] later one\n" in path.read_text()


def test_cli_moved_to_adds_no_line_to_the_list(pt, monkeypatch, capsys):
    """Regression (2026-11-30): `moved --to` wrote `  moved to: WHERE` lines into the lists. Now the file after
    `moved` has the same lines as before, one status changed, none added."""
    path = write_todo(pt)
    before = path.read_text().splitlines()
    run(pt, monkeypatch, capsys, "moved", "write docs", "--to", "TodoNauta project")
    after = path.read_text().splitlines()
    expected = ["- [m] write docs" if ln == "- [ ] write docs" else ln for ln in before]
    assert sorted(after) == sorted(expected)  # same lines, only the status of the one task changed, nothing added
    assert not [ln for ln in after if "moved to" in ln]


def test_cli_moved_takes_a_blocked_task_and_refuses_a_task_already_moved_or_done(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [b] stuck\n- [m] gone\n- [x] shipped\n")
    assert run(pt, monkeypatch, capsys, "moved", "stuck")[0] == 0
    assert "- [m] stuck" in path.read_text()
    for text in ("gone", "shipped"):
        code, _, err = run(pt, monkeypatch, capsys, "moved", text)
        assert code == 1 and "no open task matches" in err


def test_cli_moved_by_number_merges_the_inbox_like_done_does(pt, monkeypatch, capsys):
    path = write_todo(pt)
    pt.drop_in_inbox(path, "queued while you looked")
    code, _, err = run(pt, monkeypatch, capsys, "moved", "2")
    assert code == 1 and "numbers moved" in err
    assert "- [m] " not in path.read_text()  # nothing was marked


def test_moved_task_status_survives_the_other_commands(pt, monkeypatch, capsys):
    path = write_todo(pt, MOVED_LIST)
    for argv in (("fmt",), ("import",), ("add", "one more"), ("start", "waiting")):
        assert run(pt, monkeypatch, capsys, *argv)[0] == 0
    assert tasks_in(path.read_text()).count("- [m] handed over") == 1 and "- [m] a duplicate" in path.read_text()


def test_a_moved_stub_never_gets_in_the_way_of_the_open_duplicate_with_the_same_text(pt, monkeypatch, capsys):
    path = write_todo(pt, "# Current\n\n- [m] foo: bar\n- [ ] foo: bar\n- [ ] foo: bar baz\n")
    assert run(pt, monkeypatch, capsys, "start", "foo: bar")[0] == 0
    assert "- [-] foo: bar\n- [m] foo: bar\n- [ ] foo: bar baz\n" in path.read_text()
    assert run(pt, monkeypatch, capsys, "done", "foo: bar")[0] == 0
    text = path.read_text()
    assert "- [x] foo: bar" in text and "- [ ] foo: bar baz" in text
    assert text.count("- [m] foo: bar\n") == 1  # the stub is still the stub, not reopened or finished


def test_closing_a_session_whose_task_was_moved_marks_nothing(pt):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "second task")
    path = pt.proj / "TODO.md"
    path.write_text(FOUR_DOING.replace("- [-] second task", "- [m] second task"))  # the session handed it on, then closed
    before = todo_text(pt)
    assert pt.handle_hook(end_event(cwd=str(pt.proj))) is None
    assert todo_text(pt) == before


# ---- a list holds only headings, tasks and blank lines

BAD_LIST = "# Current\n\n- [ ] a\n  note\n- [ ] b\n"  # line 4 is an indented note


def test_bad_lines_flags_a_note_a_subtask_prose_and_a_whitespace_line_by_1_based_number(pt):
    lines = ["# Current", "", "- [ ] a", "  note", "  - [ ] a subtask", "some prose", "   ", "- [x] b", "# Backlog", "", "- [m] c"]
    assert pt.bad_lines(lines) == [(4, "  note"), (5, "  - [ ] a subtask"), (6, "some prose"), (7, "   ")]


def test_bad_lines_does_not_flag_headings_tasks_blank_lines_or_a_leading_front_matter_block(pt):
    assert pt.bad_lines(lines_of(SAMPLE)) == []
    assert pt.bad_lines(["---", "title: x", "  indented: y", "---", "# Current", "", "- [ ] a"]) == []


@pytest.mark.parametrize("argv", [("start", "a"), ("done", "b"), ("add", "c")])
def test_a_write_on_a_list_with_a_note_exits_1_names_the_line_and_leaves_the_file_byte_identical(pt, monkeypatch, capsys, argv):
    path = write_todo(pt, BAD_LIST)
    before = path.read_bytes()
    code, out, err = run(pt, monkeypatch, capsys, *argv)
    assert code == 1 and out == ""
    assert err.startswith("tn todo: ") and "line 4" in err and "Nothing was written" in err
    assert path.read_bytes() == before


MANY_BAD = "# Current\n\n- [ ] a\n  note\n- [ ] b\nprose here\n-no space\n- [ ]\n   \n- [ ] c\n# Backlog\n\n- x\n"  # bad: 4 6 7 8 9 13


def test_the_error_for_a_list_with_many_bad_lines_names_every_line_number_not_just_three(pt, monkeypatch, capsys):
    write_todo(pt, MANY_BAD)
    err = run(pt, monkeypatch, capsys, "add", "z: new")[2]
    assert "6 line(s)" in err and "line 4: 'note'" in err and "line 7: '-no space'" in err
    assert "(+3 more: lines 8, 9, 13)" in err


def test_the_error_for_a_list_with_one_more_bad_line_says_line_not_lines(pt):
    err = str(pt.bad_lines_error("TODO.md", [(1, "a"), (2, "b"), (3, "c"), (9, "d")], "x"))
    assert "(+1 more: line 9)" in err


def test_the_error_caps_the_numbers_it_lists_and_says_so(pt):
    bad = [(n, "x") for n in range(1, 30)]  # three quoted, 26 more: the first 20 numbers (4..23) are listed
    err = str(pt.bad_lines_error("TODO.md", bad, "x"))
    assert "(+26 more: lines 4, 5," in err and "22, 23, …)" in err and ", 24" not in err


def test_the_error_for_a_list_on_disk_ends_with_the_search_that_finds_the_bad_lines(pt, monkeypatch, capsys):
    path = write_todo(pt, MANY_BAD)
    err = run(pt, monkeypatch, capsys, "add", "z: new")[2]
    assert f"{pt.SEARCH_BAD_GREP} {path}" in err and err.rstrip().endswith(pt.SEARCH_BAD_NVIM)


@pytest.mark.skipif(shutil.which("nvim") is None or shutil.which("grep") is None, reason="needs nvim and grep")
def test_the_search_patterns_find_exactly_the_lines_bad_lines_flags(pt, tmp_path):
    path = tmp_path / "TODO.md"
    path.write_text(MANY_BAD)
    expected = [n for n, _ in pt.bad_lines(MANY_BAD.splitlines())]
    shell = subprocess.run(f"command {pt.SEARCH_BAD_GREP} {shlex.quote(str(path))}", shell=True, capture_output=True, text=True).stdout
    assert [int(row.split(":")[0]) for row in shell.splitlines()] == expected
    out = tmp_path / "nvim.out"
    subprocess.run(["nvim", "--headless", "-u", "NONE", str(path), "-c", f"redir! > {out}",
                    "-c", f"silent g{pt.SEARCH_BAD_NVIM}/echo line('.')", "-c", "redir END", "-c", "qa!"], check=True, capture_output=True)
    assert [int(n) for n in out.read_text().split()] == expected


def test_the_error_for_a_new_list_not_yet_written_has_no_search_for_a_file_that_does_not_hold_the_lines(pt):
    err = str(pt.bad_lines_error("the new TODO.md", [(1, "a")], "Nothing was written."))
    assert "Find them all" not in err


def test_the_inbox_warning_for_a_fragment_with_a_note_gives_the_search_on_that_fragment(pt, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] a\n\n# Backlog\n")
    bad = inbox_file(pt, "bad.md", "- [ ] queued\n  the note\n", age=100)
    pt.merge_inbox(path, lines_of(path.read_text()))
    assert f"{pt.SEARCH_BAD_GREP} {bad}" in capsys.readouterr().err


def test_write_lines_refuses_a_task_text_with_a_newline_and_leaves_the_file_untouched(pt):
    path = write_todo(pt)
    before = path.read_bytes()
    lines = lines_of(SAMPLE)
    pt.do_add(lines, "a\nb")  # the second half would be a line of its own once written
    with pytest.raises(pt.TodoError, match="not a heading, a task or a blank line"):
        pt.write_lines(path, lines)
    assert path.read_bytes() == before and not list(path.parent.glob("TODO.md*.tmp"))  # `TODO.md.<pid>.tmp` too


def test_merge_inbox_leaves_a_fragment_with_a_note_in_place_and_warns_but_merges_a_clean_one(pt, capsys):
    path = write_todo(pt, "# Current\n\n- [ ] a\n\n# Backlog\n")
    bad = inbox_file(pt, "bad.md", "- [ ] queued with a note\n  the note\n", age=100)
    inbox_file(pt, "good.md", "- [ ] queued clean\n", age=10)
    lines = lines_of(path.read_text())
    added, taken = pt.merge_inbox(path, lines)
    err = capsys.readouterr().err
    assert added == 1 and [f.name for f in taken] == ["good.md"]
    assert "- [ ] queued clean" in lines and not any("queued with a note" in line for line in lines)
    assert bad.read_text() == "- [ ] queued with a note\n  the note\n"  # not merged, not trimmed, still there
    assert err.startswith("not merged: ") and "todo.d/bad.md" in err and "line 2" in err


def test_the_head_of_a_list_with_a_bad_line_warns_and_still_exits_0(pt, monkeypatch, capsys):
    lines = lines_of(BAD_LIST)
    head = pt.render_head(pt.parse(lines), None, "proj", bad=pt.bad_lines(lines))
    assert head.splitlines()[-1].startswith("  ⚠ 1 line(s) are not a heading, a task or blank") and "line 4: 'note'" in head
    assert "⚠" not in pt.render_head(pt.parse(lines_of(SAMPLE)), None, "proj")
    path = write_todo(pt, BAD_LIST)
    code, out, _ = run(pt, monkeypatch, capsys, "head")
    assert code == 0 and "⚠" in out and "line 4" in out
    assert path.read_text() == BAD_LIST


# ---- a file that is not UTF-8

LATIN1 =SAMPLE.replace("write docs", "write café docs").encode("latin-1")


@pytest.mark.parametrize("argv", [("list",), ("head",), ("up-next",), ("fmt",), ("prune",), ("add", "x: y"), ("start", "later one"), ("done", "later one")])
def test_a_todo_that_is_not_utf8_is_reported_as_an_error_not_a_traceback(pt, monkeypatch, capsys, argv):
    path = pt.proj / "TODO.md"
    path.write_bytes(LATIN1)
    code, out, err = run(pt, monkeypatch, capsys, *argv)
    assert code == 1 and out == ""
    assert err.startswith("tn todo: ") and "Traceback" not in err
    assert str(path) in err and "UTF-8" in err
    assert "line 4" in err and "0xe9" in err  # where the bad byte is, so it can be fixed
    assert path.read_bytes() == LATIN1  # nothing was rewritten (a lossy decode would have corrupted it)


def test_a_bad_byte_in_a_crlf_file_is_located_by_its_line(pt, monkeypatch, capsys):
    path = pt.proj / "TODO.md"
    path.write_bytes(b"# Current\r\n\r\n- [ ] one\r\n- [ ] caf\xe9\r\n")
    assert run(pt, monkeypatch, capsys, "list")[2].count("line 4") == 1


def test_an_inbox_file_that_is_not_utf8_is_still_skipped_and_kept_not_fatal(pt, monkeypatch, capsys):
    path = write_todo(pt)
    bad = pt.proj / "todo.d" / "1.md"
    bad.parent.mkdir()
    bad.write_bytes(b"# Backlog\n\n- [ ] caf\xe9\n")
    code, out, err = run(pt, monkeypatch, capsys, "add", "x: y")
    assert code == 0 and "added to Backlog: x: y" in out and "Traceback" not in err
    assert "- [ ] x: y" in path.read_text() and bad.exists()  # the list took the task; the bad file is left for its owner


def test_the_hook_stays_silent_on_a_todo_that_is_not_utf8_and_logs_why(pt, monkeypatch, capsys):
    (pt.proj / "TODO.md").write_bytes(LATIN1)
    monkeypatch.setattr(pt.sys, "stdin", io.StringIO(json.dumps(event("SessionStart", cwd=str(pt.proj), source="startup"))))
    assert pt.cmd_hook(None) == 0
    assert capsys.readouterr().out == ""  # no half-written JSON for Claude Code to choke on
    assert "not valid UTF-8" in pt.LOG_PATH.read_text()


# ---- one session on several tasks: a visual ,mta starts a group and its first prompt names them all


def together_prompt(pt, *texts):
    """The first prompt a visual `,mta` types (todo_claude.lua `M.prompt_many`): the first task as `M.prompt` has it, then
    a paragraph, then every other task started with it as a `- [-] ` line of its own."""
    first, *rest = texts
    parts = [f"{pt.PROMPT_START} It is already started ([-]), so don't start it again:\n\n- [-] {first}"]
    if rest:
        parts.append(f"I started {len(rest)} more tasks from the same list together with it. They are [-] too:")
        parts += [f"- [-] {text}" for text in rest]
    return "\n\n".join(parts) + "\n"


def bind_together(pt, sid, *texts):
    """`sid` owns `texts`, the first one being its primary task: what the first prompt of a visual `,mta` records."""
    pt.write_binding(sid, texts[0], own=True, also=texts[1:])


def test_prompt_tasks_names_every_task_the_first_prompt_started_and_the_first_is_the_primary(pt):
    prompt = together_prompt(pt, "alpha", "beta: with a colon", "gamma")
    assert pt.prompt_tasks(prompt) == ["alpha", "beta: with a colon", "gamma"]
    assert pt.prompt_task(prompt) == "alpha"
    assert pt.prompt_title(prompt) == "▸ alpha"  # the title is the primary's, whatever follows


def test_prompt_tasks_counts_a_task_once_and_ignores_indented_lines_and_a_pasted_later_prompt(pt):
    assert pt.prompt_tasks(together_prompt(pt, "alpha", "beta", "alpha")) == ["alpha", "beta"]
    assert pt.prompt_tasks(together_prompt(pt, "alpha") + "  - [-] a subtask\n") == ["alpha"]
    assert pt.prompt_tasks("also look at\n- [-] alpha\n- [-] beta\n") == []  # not a `,mta` prompt: binds nothing
    assert pt.prompt_tasks("") == pt.prompt_tasks(None) == []


def test_a_binding_file_from_before_reads_back_as_one_task(pt):
    path = pt.task_file("old")
    path.parent.mkdir(parents=True)
    path.write_text("some task\nown\n", encoding="utf-8")
    assert pt.read_bindings("old") == (["some task"], True)
    path.write_text("some task\n", encoding="utf-8")
    assert pt.read_bindings("old") == (["some task"], False)
    assert pt.read_bindings("nobody") == ([], False)


def test_a_binding_holds_the_primary_task_first_the_owner_mark_and_the_others_led_by_a_tab(pt):
    bind_together(pt, "s1", "alpha", "beta", "gamma")
    assert pt.task_file("s1").read_text(encoding="utf-8") == "alpha\nown\n\tbeta\n\tgamma\n"
    assert pt.read_bindings("s1") == (["alpha", "beta", "gamma"], True)
    assert pt.read_binding_file("s1") == ("alpha", True)  # what everything that wants one task still reads
    assert pt.read_binding("s1") == "alpha"


def test_a_task_called_own_is_a_task_and_not_the_owner_mark(pt):
    pt.write_binding("s1", "alpha", also=["own"])
    assert pt.read_bindings("s1") == (["alpha", "own"], False)


def test_binding_a_task_the_session_holds_again_keeps_the_others_and_the_owner(pt):
    bind_together(pt, "s1", "alpha", "beta")
    pt.write_binding("s1", "alpha")  # every later prompt does this
    pt.write_binding("s1", "beta")  # a hook that settled on the second one
    assert pt.read_bindings("s1") == (["alpha", "beta"], True)  # the primary does not change


def test_binding_a_task_outside_the_set_replaces_it(pt):
    bind_together(pt, "s1", "alpha", "beta")
    pt.write_binding("s1", "gamma")  # the session moved on to another task by itself
    assert pt.read_bindings("s1") == (["gamma"], False)
    pt.write_binding("s1", "delta", own=True, also=["epsilon"])
    assert pt.read_bindings("s1") == (["delta", "epsilon"], True)


def test_the_mta_first_prompt_binds_every_task_it_started_and_names_the_session_after_the_first(pt):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    out = pt.handle_hook(event("UserPromptSubmit", cwd=cwd, prompt=together_prompt(pt, "first task", "second task", "fourth task")))
    assert out["hookSpecificOutput"]["sessionTitle"] == "▸ first task"
    assert pt.read_bindings("s1") == (["first task", "second task", "fourth task"], True)
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_title="▸ first task", prompt="go on"))
    assert pt.read_bindings("s1") == (["first task", "second task", "fourth task"], True)  # later prompts keep them


def test_the_mta_first_prompt_binds_only_the_tasks_that_are_in_progress_in_the_list(pt):
    write_todo(pt, "# Current\n\n- [-] first task\n- [ ] second task\n- [x] third task\n\n# Backlog\n")
    pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), prompt=together_prompt(pt, "first task", "second task", "third task", "gone")))
    assert pt.read_bindings("s1") == (["first task"], True)


def test_a_pasted_prompt_later_binds_no_more_tasks(pt):
    write_todo(pt, FOUR_DOING)
    cwd = str(pt.proj)
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, prompt=together_prompt(pt, "first task")))
    pt.handle_hook(event("UserPromptSubmit", cwd=cwd, session_title="▸ first task", prompt="look:\n- [-] second task\n- [-] fourth task\n"))
    assert pt.read_bindings("s1") == (["first task"], True)


def test_the_title_moves_to_the_next_bound_task_when_the_first_is_done(pt):
    write_todo(pt, FOUR_DOING.replace("- [-] first task", "- [x] first task"))
    bind_together(pt, "s1", "first task", "second task")
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ first task", prompt="go on"))
    assert out["hookSpecificOutput"]["sessionTitle"] == "▸ second task"
    assert pt.read_bindings("s1") == (["first task", "second task"], True)  # still bound to both, owned


def test_the_title_stays_on_the_primary_while_it_is_in_progress(pt):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    out = pt.handle_hook(event("UserPromptSubmit", cwd=str(pt.proj), session_title="▸ first task", prompt="go on"))
    assert "sessionTitle" not in out["hookSpecificOutput"]  # the head is new to this session, the title is not renamed


def test_bound_hint_is_the_first_task_still_in_progress_else_the_primary(pt):
    bind_together(pt, "s1", "first task", "second task", "fourth task")
    both = pt.parse(lines_of(FOUR_DOING))
    assert pt.bound_hint("s1", both) == "first task"
    second_on = pt.parse(lines_of(FOUR_DOING.replace("- [-] first task", "- [x] first task")))
    assert pt.bound_hint("s1", second_on) == "second task"
    none_on = pt.parse(lines_of(FOUR_DOING.replace("- [-]", "- [x]")))
    assert pt.bound_hint("s1", none_on) == "first task"  # nothing to follow: the primary, as before
    assert pt.bound_hint("nobody", both) == ""


# -- SessionEnd and resume with several tasks


def test_closing_a_session_blocks_every_task_it_owns_and_nothing_else(pt):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    assert pt.handle_hook(end_event(cwd=str(pt.proj))) is None
    assert todo_text(pt) == FOUR_DOING.replace("- [-] first task", "- [b] first task").replace("- [-] second task", "- [b] second task")
    log = pt.LOG_PATH.read_text()
    assert "'first task', 'second task'" in log and "marked [b]" in log


def test_closing_blocks_only_the_tasks_still_in_progress(pt):
    write_todo(pt, FOUR_DOING.replace("- [-] first task", "- [x] first task"))
    bind_together(pt, "s1", "first task", "second task")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == FOUR_DOING.replace("- [-] first task", "- [x] first task").replace("- [-] second task", "- [b] second task")


def test_closing_a_session_whose_tasks_are_all_finished_leaves_the_list_byte_for_byte(pt):
    messy = "# Current\n\n\n\n- [x] first task\n- [f] second task\n\n\n# Backlog\n"  # `tidy` would squeeze the blank lines
    write_todo(pt, messy)
    bind_together(pt, "s1", "first task", "second task")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == messy


def test_a_group_the_session_only_guessed_is_not_a_group_and_blocks_nothing(pt):
    write_todo(pt, FOUR_DOING)
    pt.write_binding("s1", "first task")  # a guess has one task and no owner
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == FOUR_DOING


def test_a_running_session_that_holds_one_of_the_tasks_keeps_that_one_in_progress(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    bind_together(pt, "s2", "third task: with a colon", "second task")  # holds the second one as one of its group
    put_live(pt, 222, "s2")
    processes(pt, monkeypatch, {222: ("Thu Nov 26 18:24:33 2026", "ttys002")})
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == FOUR_DOING.replace("- [-] first task", "- [b] first task")  # the second is s2's too
    processes(pt, monkeypatch, {})  # s2 is gone: the last one out blocks what it owns
    pt.handle_hook(end_event(sid="s2", cwd=str(pt.proj)))
    assert "- [b] second task" in todo_text(pt) and "- [b] third task: with a colon" in todo_text(pt)


def test_a_session_that_is_not_running_does_not_hold_the_tasks_of_a_group(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    bind_together(pt, "gone", "second task")
    put_live(pt, 333, "gone")
    processes(pt, monkeypatch, {})
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == FOUR_DOING.replace("- [-] first task", "- [b] first task").replace("- [-] second task", "- [b] second task")


def test_resuming_puts_every_task_the_session_owns_back_in_progress_with_the_first_on_top(pt):
    write_todo(pt, "# Current\n\n- [-] other\n- [b] first task\n- [b] second task\n\n# Backlog\n\n- [ ] later\n")
    bind_together(pt, "s1", "first task", "second task")
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))["hookSpecificOutput"]
    assert todo_text(pt) == "# Current\n\n- [-] first task\n- [-] second task\n- [-] other\n\n# Backlog\n\n- [ ] later\n"
    assert out["sessionTitle"] == "▸ first task"
    assert "'first task', 'second task'" in pt.LOG_PATH.read_text()


def test_resuming_takes_back_only_the_tasks_that_are_still_blocked(pt):
    start = "# Current\n\n- [b] first task\n- [-] second task\n- [x] third task\n\n# Backlog\n"  # the second was started again by another session
    write_todo(pt, start)
    bind_together(pt, "s1", "first task", "second task", "third task")
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert todo_text(pt) == start.replace("- [b] first", "- [-] first")


def test_resuming_a_session_that_does_not_own_its_tasks_leaves_them(pt):
    start = "# Current\n\n- [b] first task\n- [b] second task\n"
    write_todo(pt, start)
    pt.write_binding("s1", "first task")
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert todo_text(pt) == start


def test_close_resume_close_round_trip_with_a_group(pt):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "second task", "fourth task")
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] second task" in todo_text(pt) and "- [b] fourth task" in todo_text(pt)
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert [t.text for t in pt.parse(lines_of(todo_text(pt)))[:2]] == ["second task", "fourth task"]  # on top, in the group's order
    assert "[b]" not in todo_text(pt)
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert "- [b] second task" in todo_text(pt) and "- [b] fourth task" in todo_text(pt)


# -- block: /block marks the task before it closes the session (ADR-047)


def test_block_marks_the_sessions_task_now_in_place_and_keeps_the_binding(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    own(pt, "s1", "second task")
    code, out, _ = run(pt, monkeypatch, capsys, "block", "second")
    assert code == 0 and out.startswith("blocked: second task\n")
    assert todo_text(pt) == FOUR_DOING.replace("- [-] second task", "- [b] second task")  # in place, not moved
    assert pt.read_binding_file("s1") == ("second task", True)


def test_a_task_block_marked_is_left_by_the_close_and_taken_up_by_the_resume(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    own(pt, "s1", "second task")
    run(pt, monkeypatch, capsys, "block", "second task")
    blocked = todo_text(pt)
    pt.handle_hook(end_event(cwd=str(pt.proj)))
    assert todo_text(pt) == blocked  # nothing [-] is left for the hook to mark
    pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="resume"))
    assert [t.text for t in pt.parse(lines_of(todo_text(pt))) if t.status == "-"][0] == "second task"


def test_block_with_no_selector_takes_the_one_task_in_progress(pt, monkeypatch, capsys):
    write_todo(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "block")
    assert code == 0 and out.startswith("blocked: refactor loader\n") and "- [b] refactor loader" in todo_text(pt)


def test_block_leaves_a_blocked_task_as_it_is_and_refuses_any_other_status(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [b] stuck one\n- [ ] new one\n- [-] doing\n\n# Backlog\n")
    start = todo_text(pt)
    code, out, _ = run(pt, monkeypatch, capsys, "block", "stuck")
    assert code == 0 and out.startswith("already blocked: stuck one\n") and todo_text(pt) == start
    code, _, err = run(pt, monkeypatch, capsys, "block", "new one")
    assert code == 1 and "only a task in progress can be blocked: 'new one' is [ ]" in err and todo_text(pt) == start
    assert run(pt, monkeypatch, capsys, "block", "shipped")[0] == 1  # a finished task is no open task to select


def test_block_refuses_a_task_another_running_session_holds_too(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    bind_together(pt, "s1", "first task", "second task")
    bind_together(pt, "s2-holder", "third task: with a colon", "second task")
    put_live(pt, 222, "s2-holder")
    processes(pt, monkeypatch, {222: ("Thu Nov 26 18:24:33 2026", "ttys002")})
    code, _, err = run(pt, monkeypatch, capsys, "block", "second task")
    assert code == 1 and "'second task' stays [-]: running session s2-holde holds it too" in err
    assert todo_text(pt) == FOUR_DOING
    assert run(pt, monkeypatch, capsys, "block", "first task")[0] == 0  # its own task, which nobody else holds
    processes(pt, monkeypatch, {})  # the holder is gone
    assert run(pt, monkeypatch, capsys, "block", "second task")[0] == 0


def test_block_from_a_terminal_refuses_what_any_running_session_holds(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    own(pt, "s1", "second task")
    put_live(pt, 111, "s1")
    processes(pt, monkeypatch, {111: ("Thu Nov 26 18:24:33 2026", "ttys001")})
    assert run(pt, monkeypatch, capsys, "block", "second task")[0] == 1  # no CLAUDE_CODE_SESSION_ID: s1 is not the caller
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert run(pt, monkeypatch, capsys, "block", "second task")[0] == 0  # the session itself may


def test_block_by_number_is_refused_after_an_inbox_merge(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    (pt.proj / "todo.d").mkdir()
    (pt.proj / "todo.d" / "a.md").write_text("# Current\n\n- [ ] queued\n", encoding="utf-8")
    code, _, err = run(pt, monkeypatch, capsys, "block", "2")
    assert code == 1 and "the numbers moved" in err and "- [b]" not in todo_text(pt)


# -- block --unblock: the task that unblocks it, added in the same write (ADR-047's amendment of 2026-12-11)


def test_block_unblock_adds_the_unblocking_task_to_current_with_the_mark(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    own(pt, "s1", "second task")
    code, out, _ = run(pt, monkeypatch, capsys, "block", "second", "--unblock", "demo: get the signing key")
    assert code == 0 and out.startswith("blocked: second task\nadded to Current: demo: get the signing key\n")
    expected = FOUR_DOING.replace("- [-] second task", "- [b] second task").replace("- [ ] waiting\n", "- [ ] waiting\n- [ ] demo: get the signing key\n")
    assert todo_text(pt) == expected  # in Current, after the last unfinished task; the Backlog is untouched


def test_block_unblock_keeps_the_words_on_one_line(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    code, _, _ = run(pt, monkeypatch, capsys, "block", "second", "--unblock", "demo:  get the\nsigning   key ")
    assert code == 0 and "- [ ] demo: get the signing key\n" in todo_text(pt)


def test_block_unblock_over_the_line_limit_or_empty_writes_nothing(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    code, out, err = run(pt, monkeypatch, capsys, "block", "second", "--unblock", "demo: " + "word " * 60)
    assert code == 1 and out == "" and "the limit is 200" in err and todo_text(pt) == FOUR_DOING  # the task stays [-]
    for empty in ("", "   "):
        code, out, err = run(pt, monkeypatch, capsys, "block", "second", "--unblock", empty)
        assert code == 1 and out == "" and "--unblock: an empty task; nothing was blocked" in err and todo_text(pt) == FOUR_DOING


def test_block_unblock_adds_nothing_when_the_block_is_refused(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    code, _, err = run(pt, monkeypatch, capsys, "block", "waiting", "--unblock", "demo: get the signing key")
    assert code == 1 and "only a task in progress can be blocked" in err and todo_text(pt) == FOUR_DOING


def test_block_unblock_with_an_open_task_of_the_same_words_blocks_and_adds_nothing(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    code, out, _ = run(pt, monkeypatch, capsys, "block", "second", "--unblock", "  Waiting ")  # case and spaces aside
    assert code == 0 and out.startswith("blocked: second task\nalready open, not added: waiting\n")
    assert todo_text(pt) == FOUR_DOING.replace("- [-] second task", "- [b] second task")


def test_block_unblock_is_not_stopped_by_a_finished_task_of_the_same_words(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [-] doing\n- [x] get the key\n\n# Backlog\n")
    code, out, _ = run(pt, monkeypatch, capsys, "block", "doing", "--unblock", "get the key")
    assert code == 0 and "added to Current: get the key\n" in out
    assert todo_text(pt) == "# Current\n\n- [b] doing\n- [ ] get the key\n- [x] get the key\n\n# Backlog\n"


def test_block_unblock_on_a_task_already_blocked_still_adds_the_task(pt, monkeypatch, capsys):
    write_todo(pt, "# Current\n\n- [b] stuck one\n- [-] doing\n\n# Backlog\n")
    code, out, _ = run(pt, monkeypatch, capsys, "block", "stuck", "--unblock", "demo: get the key")
    assert code == 0 and out.startswith("already blocked: stuck one\nadded to Current: demo: get the key\n")
    assert todo_text(pt) == "# Current\n\n- [b] stuck one\n- [-] doing\n- [ ] demo: get the key\n\n# Backlog\n"


def test_block_with_no_unblock_adds_no_task(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    code, out, _ = run(pt, monkeypatch, capsys, "block", "second")
    assert code == 0 and "added to" not in out
    assert todo_text(pt) == FOUR_DOING.replace("- [-] second task", "- [b] second task")


# -- /clear with several tasks


def test_a_clear_hands_every_task_over_and_closing_the_new_session_blocks_them_all(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task")
    clear_then_start(pt, monkeypatch)
    assert todo_text(pt) == FOUR_DOING  # the clear itself changes nothing
    assert pt.read_bindings("s2") == (["first task", "second task"], True)
    assert not pt.handoff_file(4242).exists()  # taken once
    pt.handle_hook(end_event(sid="s2", cwd=str(pt.proj)))
    assert todo_text(pt) == FOUR_DOING.replace("- [-] first task", "- [b] first task").replace("- [-] second task", "- [b] second task")
    assert "'first task', 'second task'" in pt.LOG_PATH.read_text()


def test_the_handover_file_holds_the_tasks_and_no_owner_mark(pt, monkeypatch):
    bind_together(pt, "s1", "alpha", "beta")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.hand_over("s1")
    assert pt.handoff_file(4242).read_text(encoding="utf-8") == "alpha\n\tbeta\n"


def test_a_handover_file_from_before_still_hands_one_task_over(pt, monkeypatch):
    write_todo(pt)
    monkeypatch.setenv("CLAUDE_PID", "4242")
    pt.handoff_file(4242).parent.mkdir(parents=True)
    pt.handoff_file(4242).write_text("refactor loader\n", encoding="utf-8")
    pt.handle_hook(event("SessionStart", session_id="s2", cwd=str(pt.proj), source="clear"))
    assert pt.read_bindings("s2") == (["refactor loader"], True)


def test_two_clears_in_a_row_hand_the_whole_group_on_each_time(pt, monkeypatch):
    write_todo(pt, FOUR_DOING)
    bind_together(pt, "s1", "first task", "second task", "fourth task")
    clear_then_start(pt, monkeypatch, old="s1", new="s2")
    clear_then_start(pt, monkeypatch, old="s2", new="s3")
    assert pt.read_bindings("s3") == (["first task", "second task", "fourth task"], True)


# -- the session a task is on (nvim's ,mta reopens it)


def test_a_session_is_found_through_any_task_of_its_group(pt):
    put_transcript(pt, pt.proj, "group", together_prompt(pt, "alpha", "beta"), 100)
    for text in ("alpha", "beta"):  # no binding yet (the personal list has none): the prompt names both
        assert pt.sessions_on_task(pt.proj, text) == ["group"]
    assert pt.sessions_on_task(pt.proj, "gamma") == []
    bind_together(pt, "group", "alpha", "beta")
    assert pt.sessions_on_task(pt.proj, "beta") == ["group"]  # bound to both: either one reopens it
    assert pt.sessions_on_task(pt.proj, "alpha") == ["group"]
    assert pt.sessions_on_task(pt.proj, "gamma") == []


def test_a_session_that_moved_on_is_no_longer_on_the_tasks_of_its_group(pt):
    put_transcript(pt, pt.proj, "group", together_prompt(pt, "alpha", "beta"), 100)
    bind_together(pt, "group", "alpha", "beta")
    pt.write_binding("group", "gamma")
    assert pt.sessions_on_task(pt.proj, "alpha") == []
    assert pt.sessions_on_task(pt.proj, "beta") == []
    assert pt.sessions_on_task(pt.proj, "gamma") == ["group"]


# -- `s.todo start` inside a session that holds a group


def test_start_of_a_task_of_the_group_keeps_the_group_and_another_task_joins_it(pt, monkeypatch, capsys):
    write_todo(pt, FOUR_DOING)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    bind_together(pt, "s1", "first task", "second task")
    run(pt, monkeypatch, capsys, "start", "second task")
    assert pt.read_bindings("s1") == (["first task", "second task"], True)  # the primary does not change
    run(pt, monkeypatch, capsys, "start", "waiting")  # a task outside the group: the session is on it too, it does not leave the group
    assert pt.read_bindings("s1") == (["waiting", "first task", "second task"], True)


# ---- [w] won't do: decided against, so finished with but not completed work (TodoNauta ADR-022). Written by hand: no verb sets it.

WONT_LIST = """\
# Current

- [-] first task
- [w] not going to
- [ ] waiting
- [x] shipped

# Backlog

- [ ] later one
- [w] never mind
"""


def test_a_wont_do_task_is_parsed_but_has_no_number_and_nothing_selects_it(pt):
    tasks = pt.parse(lines_of(WONT_LIST))
    assert [t.status for t in tasks] == ["-", "w", " ", "x", " ", "w"]
    assert [t.text for t in pt.open_tasks(tasks)] == ["first task", "waiting", "later one"]  # nvim counts [ ] and [-] only
    assert pt.select(tasks, "3").text == "later one"
    for selector in ("not going to", "never mind"):
        with pytest.raises(pt.TodoError, match="no open task matches"):
            pt.select(tasks, selector)


def test_a_wont_do_line_is_a_task_for_the_line_check_and_the_parse_alike(pt):
    lines = lines_of(WONT_LIST)
    assert pt.bad_lines(lines) == [] and len(pt.parse(lines)) == 6  # one regex: a line the check accepts is a task `fmt` and `prune` see


def test_the_head_counts_a_wont_do_task_neither_as_open_nor_as_done(pt):
    head = pt.render_head(pt.parse(lines_of(WONT_LIST)), 5, "proj")
    assert head.splitlines()[0] == "proj: 1 in progress · 2 open · 1 done"  # [x] is the one done: a decision not to do it is not work done
    assert "not going to" not in head and "never mind" not in head and "blocked" not in head


def test_the_hook_head_ignores_wont_do_tasks(pt):
    write_todo(pt, WONT_LIST)
    out = pt.handle_hook(event("SessionStart", cwd=str(pt.proj), source="startup"))["hookSpecificOutput"]
    assert "not going to" not in out["additionalContext"] and "1 in progress · 2 open · 1 done" in out["additionalContext"]


def test_cli_list_shows_wont_do_tasks_only_with_all(pt, monkeypatch, capsys):
    write_todo(pt, WONT_LIST)
    assert "[w]" not in run(pt, monkeypatch, capsys, "list")[1]
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "   - [w] not going to" in out and "   - [w] never mind  (Backlog)" in out
    as_terminal(monkeypatch)
    out = run(pt, monkeypatch, capsys, "list", "--all")[1]
    assert "\x1b[35m   - [w]\x1b[0m \x1b[2mnot going to\x1b[0m\n" in out  # magenta mark, faded text: apart from green done, red dropped, cyan moved


def test_every_status_the_parser_reads_has_a_sort_key_and_a_style(pt):
    statuses = set(" -bxfmw")
    assert statuses <= set(pt.SORT_KEY) and statuses <= set(pt.TASK_STYLE)  # a missing key is a KeyError in `fmt` and `list --all`
    assert pt.WONT in pt.FINISHED and pt.WONT not in pt.DONE and pt.WONT not in pt.OPEN


def test_fmt_sinks_wont_do_tasks_with_the_finished_ones_and_keeps_the_section(pt):
    out = pt.do_fmt(lines_of(WONT_LIST))
    assert [t.status for t in pt.parse(out) if t.section == "Current"] == ["-", " ", "w", "x"]
    assert [t.status for t in pt.parse(out) if t.section == "Backlog"] == [" ", "w"]


def test_prune_removes_wont_do_tasks(pt):
    lines = lines_of(WONT_LIST)
    gone = pt.do_prune(lines)
    assert [(t.status, t.text) for t in gone] == [("w", "not going to"), ("x", "shipped"), ("w", "never mind")]
    assert tasks_in("\n".join(lines)) == ["- [-] first task", "- [ ] waiting", "- [ ] later one"]


def test_cli_prune_names_wont_do_tasks_and_dry_run_lists_them(pt, monkeypatch, capsys):
    path = write_todo(pt, WONT_LIST)
    out = run(pt, monkeypatch, capsys, "prune", "--dry-run")[1]
    assert "would remove [w]: not going to" in out and "would remove [w]: never mind" in out
    assert path.read_text() == WONT_LIST
    code, out, _ = run(pt, monkeypatch, capsys, "prune")
    assert code == 0 and out.strip() == "pruned 3 done, dropped or moved task(s): not going to | shipped | never mind"  # nvim parses this wording: not reworded for [w]


def test_archive_moves_wont_do_tasks_under_the_dated_section_with_the_finished_ones(pt):
    lines = lines_of(WONT_LIST)
    gone = pt.do_archive(lines, WHEN)
    assert [(t.status, t.text) for t in gone] == [("w", "not going to"), ("x", "shipped"), ("w", "never mind")]
    assert lines == [
        "# Current", "", "- [-] first task", "- [ ] waiting", "",
        "# Backlog", "", "- [ ] later one", "",
        HEADING, "", "- [-] first task", "- [w] not going to", "- [x] shipped", "- [w] never mind",
    ]  # fmt: skip
    assert [t.text for t in pt.parse(lines)] == ["first task", "waiting", "later one"]  # the copies below the list change no count or number


def test_cli_archive_names_wont_do_tasks_and_dry_run_lists_them(pt, monkeypatch, capsys):
    path = write_todo(pt, WONT_LIST)
    out = run(pt, monkeypatch, capsys, "archive", "--dry-run")[1]
    assert "would archive [w]: not going to" in out and path.read_text() == WONT_LIST
    code, out, _ = run(pt, monkeypatch, capsys, "archive")
    assert code == 0 and out.strip() == "archived 3 done, dropped or moved task(s) under a dated section: not going to | shipped | never mind"
    assert "- [w] not going to" not in path.read_text().split("\n# ")[0] and "- [w] not going to" in path.read_text()


def test_a_new_task_goes_above_the_wont_do_ones(pt):
    lines = lines_of("# Current\n\n- [-] a\n- [w] no\n- [x] shipped\n\n# Backlog\n")
    pt.do_add(lines, "fresh", current=True)
    assert [t.text for t in pt.parse(lines)] == ["a", "fresh", "no", "shipped"]


def test_the_inbox_adds_a_text_that_was_marked_wont_do_and_comes_back(pt):
    path = write_todo(pt, WONT_LIST)
    pt.drop_in_inbox(path, "not going to")
    lines = lines_of(WONT_LIST)
    added, taken = pt.merge_inbox(path, lines)
    assert added == 1 and len(taken) == 1  # the [w] line is not "the task, still open"
    assert [t.status for t in pt.parse(lines) if t.text == "not going to"] == ["w", " "]


def test_cli_done_drop_and_moved_refuse_a_wont_do_task_and_start_does_too(pt, monkeypatch, capsys):
    write_todo(pt, WONT_LIST)
    for verb in ("done", "drop", "moved", "start"):
        code, _, err = run(pt, monkeypatch, capsys, verb, "not going to")
        assert code == 1 and "no open task matches" in err


def test_delegate_leaves_a_wont_do_task_where_it_is(pt, monkeypatch, capsys):
    main_home(pt, monkeypatch)
    path = write_todo(pt, "# Current\n\n- [w] Main: not going to\n- [ ] Main: buy a router\n\n# Backlog\n")
    out = run(pt, monkeypatch, capsys, "delegate", "--dry-run")[1]
    assert "buy a router" in out and "not going to" not in out
    assert "- [w] Main: not going to" in path.read_text()


# -- sweep: the [-] tasks no running session holds

SWEEP_LIST = """\
# Current

- [-] held task
- [-] gone task
- [-] never bound
- [ ] open one
- [b] already blocked

# Backlog

- [ ] later
"""
STARTED = "Thu Nov 26 18:24:33 2026"


def sweep_setup(pt, monkeypatch, text=SWEEP_LIST):
    """`s1` is running and owns "held task"; `s2` owned "gone task" and is not running; nothing ever bound "never bound"."""
    path = write_todo(pt, text)
    own(pt, "s1", "held task")
    own(pt, "s2", "gone task")
    put_live(pt, 111, "s1")
    processes(pt, monkeypatch, {111: (STARTED, "ttys001")})
    return path


def test_a_dry_run_lists_the_orphans_with_why_and_writes_nothing(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    code, out, _ = run(pt, monkeypatch, capsys, "sweep")
    assert code == 0 and todo_text(pt) == SWEEP_LIST
    assert "proj: 2 [-] task(s) no running session holds" in out
    assert "would mark [b]: gone task" in out and "its session s2 is gone and its SessionEnd did not block it" in out
    assert "would mark [b]: never bound" in out and "no session ever bound it" in out
    assert "held task" not in out and "dry run: nothing written" in out
    assert not (pt.STATE_DIR / pt.SIGHTINGS).exists()  # no --grace: no clock kept


def test_apply_marks_only_the_orphans_blocked_and_logs_it(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    code, out, _ = run(pt, monkeypatch, capsys, "sweep", "--apply")
    assert code == 0 and "marked [b]: 2 of 2" in out
    text = todo_text(pt)
    assert "- [-] held task" in text and "- [b] gone task" in text and "- [b] never bound" in text
    assert "- [ ] open one" in text and "- [b] already blocked" in text and "- [ ] later" in text
    assert "sweep: no running session holds 'gone task', 'never bound', marked [b]" in pt.LOG_PATH.read_text()
    assert "every [-] task has a running session" in run(pt, monkeypatch, capsys, "sweep")[1]  # nothing left to find


def test_a_guessed_binding_of_a_running_session_holds_a_task_too(pt, monkeypatch, capsys):
    write_todo(pt)  # SAMPLE: one [-] task, "refactor loader"
    pt.write_binding("s1", "refactor loader")  # not owned: worked out from the title or the only [-] task
    put_live(pt, 111, "s1")
    processes(pt, monkeypatch, {111: (STARTED, "ttys001")})
    assert "every [-] task has a running session" in run(pt, monkeypatch, capsys, "sweep")[1]
    processes(pt, monkeypatch, {})  # the session is gone: a guess is no reason to keep the task, and the reason says so
    out = run(pt, monkeypatch, capsys, "sweep")[1]
    assert "would mark [b]: refactor loader" in out and "only a guessed binding (session s1), and that session is gone" in out


def test_a_registry_file_whose_process_is_gone_holds_nothing(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    processes(pt, monkeypatch, {})  # s1's process died and left its file behind
    assert "3 [-] task(s) no running session holds" in run(pt, monkeypatch, capsys, "sweep")[1]


def test_all_scans_every_projects_list_and_goes_on_past_an_unreadable_one(pt, monkeypatch, capsys):
    projects = pt.HOME / "Documents" / "Projects"
    for name, text in (("Alpha", "# Current\n\n- [-] alpha orphan\n"), ("Beta", "# Current\n\n- [ ] nothing started\n")):
        (projects / name).mkdir(parents=True)
        (projects / name / "TODO.md").write_text(text, encoding="utf-8")
    (projects / "Broken").mkdir()
    (projects / "Broken" / "TODO.md").write_bytes(b"# Current\n\n- [-] caf\xe9\n")  # not UTF-8
    (projects / "NoList").mkdir()
    write_todo(pt)  # the list in the current folder is not one of the projects: --all leaves it alone
    code, out, err = run(pt, monkeypatch, capsys, "sweep", "--all", "--apply")
    assert code == 0 and "Alpha: 1 [-] task(s)" in out and "Beta" not in out and "refactor loader" not in out
    assert (projects / "Alpha" / "TODO.md").read_text() == "# Current\n\n- [b] alpha orphan\n"
    assert (projects / "Beta" / "TODO.md").read_text() == "# Current\n\n- [ ] nothing started\n"
    assert "Broken" in err and todo_text(pt) == SAMPLE


def test_grace_marks_a_task_only_when_an_earlier_run_saw_it_too(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(pt.time, "time", lambda: clock[0])
    out = run(pt, monkeypatch, capsys, "sweep", "--apply", "--grace", "10")[1]
    assert "waits 10 more min (--grace 10): gone task" in out and "marked [b]: 0 of 2; 2 wait for --grace" in out
    assert todo_text(pt) == SWEEP_LIST
    clock[0] += 5 * 60
    out = run(pt, monkeypatch, capsys, "sweep", "--apply", "--grace", "10")[1]
    assert "waits 5 more min" in out and todo_text(pt) == SWEEP_LIST
    clock[0] += 5 * 60
    out = run(pt, monkeypatch, capsys, "sweep", "--apply", "--grace", "10")[1]
    assert "marked [b]: 2 of 2" in out and "- [b] gone task" in todo_text(pt) and "- [b] never bound" in todo_text(pt)
    assert json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text()) == {}  # a marked task keeps no clock


def test_a_dry_run_starts_the_grace_clock_too_but_marks_nothing(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(pt.time, "time", lambda: clock[0])
    run(pt, monkeypatch, capsys, "sweep", "--grace", "10")
    assert len(json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text())) == 2
    clock[0] += 11 * 60
    out = run(pt, monkeypatch, capsys, "sweep", "--grace", "10")[1]
    assert "would mark [b]: gone task" in out and todo_text(pt) == SWEEP_LIST


def test_a_task_a_session_takes_up_again_loses_its_clock(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(pt.time, "time", lambda: clock[0])
    run(pt, monkeypatch, capsys, "sweep", "--grace", "10")
    put_live(pt, 222, "s2")  # s2 was resumed
    processes(pt, monkeypatch, {111: (STARTED, "ttys001"), 222: (STARTED, "ttys002")})
    clock[0] += 10 * 60
    out = run(pt, monkeypatch, capsys, "sweep", "--apply", "--grace", "10")[1]
    text = todo_text(pt)
    assert "- [-] gone task" in text and "gone task" not in out and "- [b] never bound" in text
    assert "gone task" not in (pt.STATE_DIR / pt.SIGHTINGS).read_text()


def test_the_grace_clock_of_a_list_that_was_not_scanned_is_kept(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    (pt.STATE_DIR / pt.SIGHTINGS).write_text(json.dumps({"/elsewhere/TODO.md\tsome task": 5.0}))
    run(pt, monkeypatch, capsys, "sweep", "--grace", "10")
    assert json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text())["/elsewhere/TODO.md\tsome task"] == 5.0


def test_apply_leaves_a_task_that_changed_between_the_scan_and_the_write(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    real = pt.mutate

    def racing(path, fn, **kw):
        path.write_text(path.read_text().replace("- [-] gone task", "- [x] gone task"))  # finished by someone meanwhile
        return real(path, fn, **kw)

    monkeypatch.setattr(pt, "mutate", racing)
    out = run(pt, monkeypatch, capsys, "sweep", "--apply")[1]
    text = todo_text(pt)
    assert "- [x] gone task" in text and "- [b] never bound" in text and "marked [b]: 1 of 2" in out


def test_a_running_session_in_the_folder_that_holds_no_task_is_flagged(pt, monkeypatch, capsys):
    sweep_setup(pt, monkeypatch)
    (pt.HOME / ".claude" / "sessions" / "222.json").write_text(
        json.dumps({"pid": 222, "sessionId": "s3", "procStart": STARTED, "cwd": str(pt.proj / "sub")}), encoding="utf-8"
    )
    processes(pt, monkeypatch, {111: (STARTED, "ttys001"), 222: (STARTED, "ttys002")})
    assert "note: 1 running session(s) in this folder hold no task" in run(pt, monkeypatch, capsys, "sweep")[1]


def test_running_sessions_are_the_live_registry_entries_and_an_empty_id_finds_none(pt, monkeypatch):
    for pid, sid in ((111, "s1"), (222, "s2"), (333, "s3")):
        put_live(pt, pid, sid)
    processes(pt, monkeypatch, {111: (STARTED, "ttys001"), 222: (STARTED, "??")})  # 333 is gone
    assert sorted((sid, live["pid"], live["tty"]) for sid, _, live in pt.running_sessions()) == [("s1", 111, "/dev/ttys001"), ("s2", 222, "")]
    assert [sid for sid, _, _ in pt.running_sessions("s2")] == ["s2"]
    assert pt.live_session("") is None and pt.live_session(None) is None


def test_sweep_is_one_of_the_verbs(pt, capsys):
    with pytest.raises(SystemExit):
        pt.main(["--help"])
    assert "sweep" in capsys.readouterr().out


def test_two_sweeps_writing_the_sightings_at_once_do_not_share_a_temp_file(pt, monkeypatch):
    """Every SessionStart sweeps, so two run at once: with one shared `orphans.tmp` the second rename found no file."""
    real_replace, seen = pt.Path.replace, []

    def replace(self, target):
        seen.append(self.name)
        if len(seen) == 1:  # another sweep, a process of its own, writes between this one's write and its rename
            with monkeypatch.context() as other:
                other.setattr(pt.os, "getpid", lambda: 4242)
                pt.write_sightings({"b": 2})
        return real_replace(self, target)

    monkeypatch.setattr(pt.Path, "replace", replace)
    pt.write_sightings({"a": 1})
    assert seen == [f"orphans.json.{os.getpid()}.tmp", "orphans.json.4242.tmp"]  # one name per process
    assert pt.read_sightings() == {"a": 1}  # the last rename wins, as before
    assert not list(pt.STATE_DIR.glob("*.tmp"))


def test_a_failed_sightings_write_leaves_no_temp_file_and_the_old_clock(pt, monkeypatch):
    pt.write_sightings({"a": 1})

    def boom(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(pt.Path, "replace", boom)
    with pytest.raises(OSError):
        pt.write_sightings({"a": 1, "b": 2})
    assert pt.read_sightings() == {"a": 1} and not list(pt.STATE_DIR.glob("*.tmp"))


# -- SessionStart sweeps its list for the [-] tasks whose owner session is gone (a killed terminal sends no SessionEnd)


def start_event(pt, sid="s9", source="startup"):
    return event("SessionStart", cwd=str(pt.proj), session_id=sid, source=source)


def fails(*_args, **_kwargs):
    raise RuntimeError("must not run")


def frozen_clock(pt, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(pt.time, "time", lambda: clock[0])
    return clock


def test_session_start_times_a_dead_owners_task_and_marks_it_once_the_grace_is_over(pt, monkeypatch):
    sweep_setup(pt, monkeypatch)
    clock = frozen_clock(pt, monkeypatch)
    pt.handle_hook(start_event(pt, sid="s8"))
    assert todo_text(pt) == SWEEP_LIST  # first seen now: a tab still starting is not blocked under it
    assert len(json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text())) == 2  # every orphan is timed, as `sweep` times them
    clock[0] += (pt.SESSION_GRACE - 1) * 60
    pt.handle_hook(start_event(pt, sid="s9"))
    assert todo_text(pt) == SWEEP_LIST
    clock[0] += 60
    out = pt.handle_hook(start_event(pt, sid="s10"))["hookSpecificOutput"]
    text = todo_text(pt)
    assert "- [b] gone task" in text and "- [-] held task" in text
    assert "- [-] never bound" in text  # no owner: maybe the user's own mark, left for a `sweep` by hand
    assert "[b] gone task" in out["additionalContext"]  # the head is read after the mark
    assert "SessionStart sweep: s10 found the owner session of 'gone task' gone, marked [b]" in pt.LOG_PATH.read_text()
    assert list(json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text())) == [pt.sighting_key(pt.proj / "TODO.md", "never bound")]


def test_session_start_leaves_a_task_only_a_guessed_binding_of_a_gone_session_names(pt, monkeypatch):
    write_todo(pt)  # SAMPLE: one [-] task, "refactor loader"
    pt.write_binding("s2", "refactor loader")  # guessed, and s2 is not running
    processes(pt, monkeypatch, {})
    clock = frozen_clock(pt, monkeypatch)
    pt.handle_hook(start_event(pt))
    clock[0] += pt.SESSION_GRACE * 60
    pt.handle_hook(start_event(pt))
    assert todo_text(pt) == SAMPLE


def test_the_starting_session_holds_its_own_tasks_though_the_registry_does_not_name_it_yet(pt, monkeypatch):
    sweep_setup(pt, monkeypatch)  # s2 owns "gone task" and has no registry entry
    clock = frozen_clock(pt, monkeypatch)
    pt.handle_hook(start_event(pt, sid="s8"))
    clock[0] += pt.SESSION_GRACE * 60
    pt.handle_hook(start_event(pt, sid="s2", source="resume"))  # s2 itself comes back
    assert "- [-] gone task" in todo_text(pt)


def test_a_task_started_again_is_timed_anew_so_the_tab_opened_for_it_is_not_blocked(pt, monkeypatch):
    sweep_setup(pt, monkeypatch)
    clock = frozen_clock(pt, monkeypatch)
    pt.handle_hook(start_event(pt, sid="s8"))
    path = pt.proj / "TODO.md"
    path.write_text(SWEEP_LIST.replace("- [-] gone task", "- [ ] gone task"))  # put back by hand: no longer an orphan
    clock[0] += 60
    pt.handle_hook(start_event(pt, sid="s9"))
    assert pt.sighting_key(path, "gone task") not in json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text())
    path.write_text(SWEEP_LIST)  # `,mta` starts it again (s2's old owned binding still names it); its tab starts now
    clock[0] += pt.SESSION_GRACE * 60
    pt.handle_hook(start_event(pt, sid="s10"))
    assert "- [-] gone task" in todo_text(pt)


def test_a_list_with_no_task_in_progress_asks_no_ps_and_clears_its_clock(pt, monkeypatch):
    path = write_todo(pt, "# Current\n\n- [ ] open one\n")
    (pt.STATE_DIR).mkdir(parents=True, exist_ok=True)
    stale = {pt.sighting_key(path, "open one"): 5.0, "/elsewhere/TODO.md\tother": 6.0}
    (pt.STATE_DIR / pt.SIGHTINGS).write_text(json.dumps(stale))
    monkeypatch.setattr(pt, "running_sessions", fails)
    pt.handle_hook(start_event(pt))
    assert json.loads((pt.STATE_DIR / pt.SIGHTINGS).read_text()) == {"/elsewhere/TODO.md\tother": 6.0}


def test_a_failed_session_start_sweep_is_logged_and_the_head_still_goes_out(pt, monkeypatch):
    write_todo(pt)
    monkeypatch.setattr(pt, "sweep_dead_owners", fails)
    out = pt.handle_hook(start_event(pt))["hookSpecificOutput"]
    assert "proj: 1 in progress" in out["additionalContext"] and "Traceback" in pt.LOG_PATH.read_text()


# ---- add --sorted: several tasks at once, their order kept for sorter (ADR-053)


def fake_record(pt, monkeypatch, stderr="recorded the order of 2 line(s): 1 pair(s)\n", returncode=0):
    """Stand in for `sorter --record`; any other command runs for real. Returns the (argv, input file) it was sent."""
    calls, real = [], pt.subprocess.run

    def fake_run(argv, *args, **kwargs):
        if "--record" in argv:
            calls.append((argv, Path(argv[-1]).read_text(encoding="utf-8")))
            return subprocess.CompletedProcess(argv, returncode, "", stderr)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    return calls


def test_add_sorted_adds_each_argument_as_a_task_in_order_and_records_the_order(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch, "recorded the order of 3 line(s): 3 pair(s)\n")
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: first one", "area: second one", "area: third one")
    assert code == 0 and err == ""
    backlog = [line for line in path.read_text().splitlines()[path.read_text().splitlines().index("# Backlog"):] if line.startswith("- [")]
    assert backlog == ["- [ ] later one", "- [ ] area: first one", "- [ ] area: second one", "- [ ] area: third one", "- [f] abandoned"]
    ((argv, sent),) = calls  # the lines exactly as `sort` hands them to sorter: its cache is keyed on them
    assert argv[:2] == [str(pt.SORT_HUMAN), "--record"]
    assert sent == "- [ ] area: first one\n- [ ] area: second one\n- [ ] area: third one\n"
    assert out.index("added to Backlog: area: first one") < out.index("added to Backlog: area: third one")
    assert "order kept for sort: sorter recorded the order of 3 line(s): 3 pair(s)" in out


def test_add_sorted_current_goes_to_current_in_order(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_record(pt, monkeypatch)
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "--current", "area: one first", "area: one second")[0] == 0
    current = [line for line in path.read_text().splitlines()[: path.read_text().splitlines().index("# Backlog")] if line.startswith("- [")]
    assert current[-3:] == ["- [-] refactor loader", "- [ ] area: one first", "- [ ] area: one second"]


@pytest.mark.parametrize(
    "argv, why",
    [
        (["area: alone"], "two or more"),
        (["fix", "the", "parser"], "one-word task"),  # one task typed without quotes is not three tasks
        (["area: same", "area: same"], "the same task twice"),
        (["area: one", " "], "an empty task"),
    ],
)
def test_add_sorted_refuses_what_is_not_a_list_of_tasks_and_writes_nothing(pt, monkeypatch, capsys, argv, why):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", *argv)
    assert code == 1 and out == "" and why in err
    assert path.read_text() == SAMPLE and calls == []


def test_add_without_sorted_still_joins_the_words_and_runs_no_record(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    assert run(pt, monkeypatch, capsys, "add", "fix", "the", "parser")[0] == 0
    assert "- [ ] fix the parser\n" in path.read_text() and calls == []


def test_add_sorted_checks_every_task_before_writing_any(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    monkeypatch.setattr(pt, "similar_task", lambda text, candidates, say=None, private=None: "write docs" if "docs" in text else None)
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: new thing", "area: the docs again", "area: last")
    assert code == 1 and out == ""
    assert "none of the 3 tasks was added" in err and "  - area: the docs again\nrepeats\n  - write docs" in err
    assert path.read_text() == SAMPLE and calls == []


def test_add_sorted_compares_each_task_with_the_ones_before_it_in_the_batch(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_record(pt, monkeypatch)
    seen = []
    monkeypatch.setattr(pt, "similar_task", lambda text, candidates, say=None, private=None: seen.append((text, list(candidates))))
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "area: one first", "area: one second")[0] == 0
    (first, before_first), (second, before_second) = seen
    assert "area: one first" not in before_first and before_second == before_first + ["area: one first"]


def test_add_sorted_refuses_the_same_words_as_an_earlier_task_of_the_batch(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_record(pt, monkeypatch)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: one thing", "Area:  one  thing")
    assert code == 1 and "none of the 2 tasks was added" in err and path.read_text() == SAMPLE


def test_add_sorted_not_duplicate_and_no_limit_apply_to_the_whole_batch(pt, monkeypatch, capsys):
    path = write_todo(pt)
    fake_record(pt, monkeypatch)
    monkeypatch.setattr(pt, "similar_task", lambda *a, **k: pytest.fail("--not-duplicate skips the check"))
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "--not-duplicate", "area: the docs", "area: more docs")[0] == 0
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "--no-limit", "area: " + "x" * 300, "area: short one")[0] == 0
    assert "- [ ] area: more docs\n" in path.read_text() and "x" * 300 in path.read_text()


def test_add_sorted_refuses_the_batch_when_one_line_is_over_the_limit(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: short one", "area: " + long_text(pt.LINE_MAX - 5))
    assert code == 1 and "limit is" in err and path.read_text() == SAMPLE and calls == []


def test_add_sorted_keeps_the_tasks_and_warns_when_the_order_cannot_be_recorded(pt, monkeypatch, capsys):
    path = write_todo(pt)  # the fixture's sorter does not exist
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: one first", "area: one second")
    assert code == 0 and "- [ ] area: one second\n" in path.read_text()
    assert "the tasks were added, but their order was not kept for `sort`" in err and "order kept" not in out


def test_add_sorted_passes_on_a_record_that_fails(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_record(pt, monkeypatch, stderr="Traceback ...\nsqlite3.OperationalError: database is locked\n", returncode=1)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: one first", "area: one second")
    assert code == 0 and "order was not kept for `sort`: sorter: sqlite3.OperationalError: database is locked" in err


def test_add_sorted_inbox_queues_each_task_and_records_the_order(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    code, out, _ = run(pt, monkeypatch, capsys, "add", "--sorted", "--inbox", "area: one first", "area: one second")
    assert code == 0 and path.read_text() == SAMPLE and len(pt.inbox_files(path)) == 2
    assert "queued in todo.d/ for Backlog: area: one first" in out and len(calls) == 1


def test_add_sorted_records_the_order_again_as_mtt_delivers_a_task_to_another_project(pt, monkeypatch, capsys):
    """sorter's cache is keyed on the whole line, and `delegate` drops the routing label: the order recorded under
    the label would never reach Music's `sort`, so it is recorded again as the lines read once `,mtt` moved them."""
    delegation_home(pt, monkeypatch)
    write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    batch = ("Music: pay the tax", "area: stays here", "Music!!: renew the passport", "claude: fix the hook")
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", *batch)
    assert code == 0 and err == ""
    (_, here), (_, there) = calls
    assert here == "".join(f"- [ ] {text}\n" for text in batch)  # as `sort` reads them in this list, until `,mtt` runs
    # the label goes, except with `!` (delegate keeps it); a task that stays reads as written
    assert there == "- [ ] pay the tax\n- [ ] area: stays here\n- [ ] Music!!: renew the passport\n- [ ] fix the hook\n"
    assert "order kept for sort once ,mtt moves them: sorter recorded" in out


def test_add_sorted_records_once_when_mtt_would_change_no_line(pt, monkeypatch, capsys):
    delegation_home(pt, monkeypatch)
    write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    # this list's own project, no project of that name, a recurring task, a `!` label: `delegate` changes none of them
    batch = ("Demo: this list's own", "nvim: no project of that name", "Music: renew the card+", "Music!!: keeps its label")
    assert run(pt, monkeypatch, capsys, "add", "--sorted", *batch)[0] == 0
    assert len(calls) == 1


def test_add_sorted_records_the_lines_delegate_queues_in_the_other_projects(pt, monkeypatch, capsys):
    """The guard against drift between the two: what `add` records for after `,mtt` is what `delegate` writes."""
    root = delegation_home(pt, monkeypatch)
    write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "Music: pay the tax", "Music!!: renew the passport", "Claude: fix the hook")[0] == 0
    assert run(pt, monkeypatch, capsys, "delegate")[0] == 0
    queued = {line for name in ("Music", "Claude") for body in inbox_of(root, name).values() for line in body.splitlines() if line.startswith("- [")}
    assert queued == set(calls[1][1].splitlines()) and len(queued) == 3


def test_add_sorted_records_an_exploratory_task_as_delegate_queues_it(pt, monkeypatch, capsys):
    """A task that ends in a lone `+` (ADR-017) moves at `,mtt` with its `+`, so the order is recorded for the moved line."""
    root = delegation_home(pt, monkeypatch)
    write_todo(pt)
    calls = fake_record(pt, monkeypatch)
    assert run(pt, monkeypatch, capsys, "add", "--sorted", "Music: pay the tax", "Music: explore the rules +")[0] == 0
    assert run(pt, monkeypatch, capsys, "delegate")[0] == 0
    queued = {line for body in inbox_of(root, "Music").values() for line in body.splitlines() if line.startswith("- [")}
    assert queued == {"- [ ] pay the tax", "- [ ] explore the rules +"} == set(calls[1][1].splitlines())


def test_add_sorted_keeps_the_tasks_and_warns_when_their_route_cannot_be_read(pt, monkeypatch, capsys):
    path = write_todo(pt)
    calls = fake_record(pt, monkeypatch)

    def broken(texts, folder):
        raise OSError("t.delegate: no such file")

    monkeypatch.setattr(pt, "delivered_texts", broken)
    code, out, err = run(pt, monkeypatch, capsys, "add", "--sorted", "area: one first", "area: one second")
    assert code == 0 and "- [ ] area: one second\n" in path.read_text() and len(calls) == 1
    assert "order was not kept for `sort` once ,mtt moves them: t.delegate: no such file" in err


def test_add_sorted_warns_about_each_bad_date_label(pt, monkeypatch, capsys):
    write_todo(pt)
    fake_record(pt, monkeypatch)
    code, _, err = run(pt, monkeypatch, capsys, "add", "--sorted", "a: 26-12-02: meeting: x", "b: 26-12-03: meeting: y")
    assert code == 0 and err.count("breaks the dated shape") == 2


def test_explore_hint_names_add_sorted(pt):
    assert "tn todo add --sorted" in pt.explore_hint("Learn: SQL window functions +")


def test_explore_hint_asks_for_the_next_iteration_not_each_thing_found(pt):
    hint = pt.explore_hint("Learn: SQL window functions +")  # TodoNauta ADR-017, narrowed to the next iteration
    assert "what the next iteration needs" in hint and "not every feature that might be needed" in hint
    assert "record each thing found" not in hint
