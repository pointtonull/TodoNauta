"""`tn ask` and its hook (ADR-013, ADR-040): the loop that opens the form, the opener contract, the hook's pass-through cases.

Nothing here needs nvim, a terminal or the user: the opener is a shell script that runs its last argument, and the editor
is a script that plays back edits written by the test (a step is a list of [old, new] replacements, "cancel", or a number
for an exit status).
"""

import io
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from todonauta import ask
from todonauta.ask import form as formlib
from todonauta.ask import hook, openers, session, tab_status

SRC = Path(__file__).resolve().parent.parent / "src"

SPEC = {
    "questions": [
        {"question": "Where does it live?", "header": "Home", "multiSelect": False,
         "options": [{"label": "Inside TodoNauta (Recommended)", "description": "next to the picker"},
                     {"label": "A new project", "description": "its own repo"}]},
        {"question": "Which tasks?", "header": "Tasks", "multiSelect": True,
         "options": [{"label": "first", "description": ""}, {"label": "second", "description": ""}]},
    ]
}
PICK = [["- ( ) A new project", "- (x) A new project"], ["- [ ] second", "- [x] second"]]

FAKE_EDITOR = '''\
import json, os, sys
form = sys.argv[1]
script = os.environ["FAKE_SCRIPT"]
steps = json.load(open(script))
counter = script + ".n"
n = int(open(counter).read()) if os.path.exists(counter) else 0
open(counter, "w").write(str(n + 1))
open(f"{script}.seen.{n}", "w").write(open(form).read())
step = steps[min(n, len(steps) - 1)]
if step == "cancel":
    sys.exit(1)
if isinstance(step, int):
    sys.exit(step)
text = open(form).read()
for old, new in step:
    assert old in text, f"{old!r} is not in the form"
    text = text.replace(old, new, 1)
open(form, "w").write(text)
'''


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.dir = tmp_path / "state"
        opener = tmp_path / "opener"
        opener.write_text('#!/bin/sh\nexec sh -c "$1"\n')
        opener.chmod(opener.stat().st_mode | stat.S_IEXEC)
        editor = tmp_path / "fake_editor.py"
        editor.write_text(FAKE_EDITOR)
        self.script = tmp_path / "script.json"
        monkeypatch.setenv("TN_ASK_SPLIT", str(opener))
        monkeypatch.setenv("TN_ASK_EDITOR", shlex.join([sys.executable, str(editor)]))
        monkeypatch.setenv("TN_ASK_DIR", str(self.dir))
        monkeypatch.setenv("TN_ASK_AWAY_AFTER", "inf")  # the real idle time must not decide a test
        monkeypatch.setenv("FAKE_SCRIPT", str(self.script))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))  # never the developer's config.toml: it names a real sorter
        for name in ("ITERM_SESSION_ID", "CLAUDECODE"):  # pytest run from a Claude session must not mark its own tab
            monkeypatch.delenv(name, raising=False)

    def play(self, *steps):
        self.script.write_text(json.dumps(list(steps)))

    def seen(self, n):
        return Path(f"{self.script}.seen.{n}").read_text()

    def opened(self):
        return len(list(self.script.parent.glob("script.json.seen.*")))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


@pytest.fixture
def questions(tmp_path):
    path = tmp_path / "questions.json"
    path.write_text(json.dumps(SPEC))
    return path


def run_ask(*argv, capsys):
    code = ask.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---- the loop -------------------------------------------------------------------------------------------------------


def test_a_marked_form_comes_back_as_json_and_exit_0(rig, questions, capsys):
    rig.play(PICK)
    code, out, _ = run_ask(str(questions), capsys=capsys)
    result = json.loads(out)
    assert code == 0 and result["status"] == "sent" and result["unchanged"] is False
    first, second = result["questions"]
    assert first["selected"] == ["A new project"]
    assert first["ranking"] == ["Inside TodoNauta (Recommended)", "A new project"]  # the sender's label, verbatim
    assert second["selected"] == ["second"] and second["unmarked"] is False
    assert Path(result["form"]).read_text().count("(x)") == 1


def test_an_untouched_form_is_sent_but_says_so(rig, questions, capsys):
    rig.play([])
    code, out, _ = run_ask(str(questions), capsys=capsys)
    result = json.loads(out)
    assert code == 0 and result["unchanged"] is True
    assert all(question["unmarked"] for question in result["questions"])


def test_cq_is_a_cancel_not_an_answer(rig, questions, capsys):
    rig.play("cancel")
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 1 and json.loads(out)["status"] == "cancelled"


def test_a_pane_that_closed_without_a_status_is_a_cancel(rig, questions, capsys, tmp_path, monkeypatch):
    killer = tmp_path / "killer"
    killer.write_text("#!/bin/sh\nexit 0\n")  # returns at once and runs nothing: no rc file
    killer.chmod(0o755)
    monkeypatch.setenv("TN_ASK_SPLIT", str(killer))
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 1 and json.loads(out)["status"] == "cancelled"


def test_a_form_with_a_problem_is_sent_back_with_the_error_on_top(rig, questions, capsys):
    two_marks = [["- ( ) A new project", "- (x) A new project"], ["- ( ) ★ Inside", "- (x) ★ Inside"]]
    rig.play(two_marks, [["- (x) ★ Inside", "- ( ) ★ Inside"]])  # the second time the user takes one mark off
    code, out, err = run_ask(str(questions), capsys=capsys)
    result = json.loads(out)
    assert code == 0 and result["questions"][0]["selected"] == ["A new project"]
    assert rig.opened() == 2
    assert rig.seen(1).startswith("<!-- tn ask: this form has problems")
    assert "takes one `( )`" in rig.seen(1)
    assert "1 problem(s)" in err


def test_a_form_that_stays_wrong_is_given_up_after_three_rounds(rig, questions, capsys):
    rig.play([["- ( ) A new project", "- (x) A new project"], ["- ( ) ★ Inside", "- (x) ★ Inside"]], [])
    code, out, _ = run_ask(str(questions), capsys=capsys)
    result = json.loads(out)
    assert code == 3 and result["status"] == "invalid" and result["errors"]
    assert rig.opened() == session.MAX_ROUNDS


def test_the_banner_is_not_stacked_on_a_second_round(rig, questions, capsys):
    rig.play([["- ( ) A new project", "- (x) A new project"], ["- ( ) ★ Inside", "- (x) ★ Inside"]], [])
    run_ask(str(questions), capsys=capsys)
    assert rig.seen(2).count("this form has problems") == 1


def test_the_editor_is_wrapped_so_a_failed_status_does_not_leave_the_pane(rig, questions, capsys):
    rig.play(7)  # an editor that crashes: any non-zero is a cancel, and the opener's own exit is 0
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 1 and json.loads(out)["status"] == "cancelled"


def test_the_form_is_kept_next_to_the_questions_in_the_state_dir(rig, questions, capsys):
    rig.play(PICK)
    _, out, _ = run_ask(str(questions), capsys=capsys)
    form = Path(json.loads(out)["form"])
    assert form.parent == rig.dir and form.suffix == ".md"


def test_questions_inside_the_state_dir_share_their_stem_with_the_form(rig, capsys):
    # what the hook writes: `tn ask <stem>.json` must write <stem>.md, the file its deny message names
    rig.dir.mkdir()
    saved = rig.dir / "20261206-101500-1.json"
    saved.write_text(json.dumps(SPEC))
    rig.play(PICK)
    _, out, _ = run_ask(str(saved), capsys=capsys)
    assert Path(json.loads(out)["form"]) == rig.dir / "20261206-101500-1.md"


def test_questions_can_come_from_stdin(rig, capsys, monkeypatch):
    rig.play(PICK)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(SPEC)))
    code, out, _ = run_ask("-", capsys=capsys)
    assert code == 0 and json.loads(out)["status"] == "sent"


def test_a_bare_list_of_questions_works(rig, capsys, tmp_path):
    path = tmp_path / "bare.json"
    path.write_text(json.dumps(SPEC["questions"]))
    rig.play(PICK)
    code, _, _ = run_ask(str(path), capsys=capsys)
    assert code == 0


def test_context_is_shown_in_the_form(rig, capsys, tmp_path):
    path = tmp_path / "ctx.json"
    path.write_text(json.dumps({**SPEC, "context": "The picker is slow.\n# not a heading"}))
    rig.play([])
    run_ask(str(path), capsys=capsys)
    assert "## Context" in rig.seen(0) and "The picker is slow." in rig.seen(0) and "\\# not a heading" in rig.seen(0)


# ---- setup problems are exit 2 -------------------------------------------------------------------------------------


def test_bad_questions_are_exit_2_before_anything_opens(rig, capsys, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"questions": []}))
    rig.play([])
    code, _, err = run_ask(str(path), capsys=capsys)
    assert code == 2 and "non-empty list" in err and rig.opened() == 0


def test_unreadable_questions_are_exit_2(rig, capsys, tmp_path):
    with pytest.raises(SystemExit) as stop:
        ask.main([str(tmp_path / "missing.json")])
    assert "cannot read the questions" in str(stop.value)


def test_no_opener_and_no_terminal_says_what_to_set(rig, questions, capsys, monkeypatch):
    monkeypatch.delenv("TN_ASK_SPLIT")
    code, _, err = run_ask(str(questions), capsys=capsys)  # pytest's stdin is not a tty
    assert code == 2 and "TN_ASK_SPLIT" in err


def test_while_the_user_is_away_the_split_is_not_opened(rig, questions, capsys, monkeypatch):
    monkeypatch.setenv("TN_ASK_AWAY_AFTER", "300")
    monkeypatch.setattr(hook, "idle_seconds", lambda: 301.0)
    code, out, err = run_ask(str(questions), capsys=capsys)
    assert code == 2 and "the user is away" in err and not out and rig.opened() == 0


def test_a_failing_opener_is_exit_2(rig, questions, capsys, monkeypatch, tmp_path):
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nexit 9\n")
    broken.chmod(0o755)
    monkeypatch.setenv("TN_ASK_SPLIT", str(broken))
    code, _, err = run_ask(str(questions), capsys=capsys)
    assert code == 2 and "exit 9" in err


def test_an_opener_that_hangs_after_the_form_is_saved_is_not_waited_on(rig, questions, capsys, monkeypatch, tmp_path):
    pid_file = tmp_path / "opener.pid"
    hung = tmp_path / "hung"  # runs the line, then never returns: a split helper whose iTerm2 connection dropped
    hung.write_text(f'#!/bin/sh\necho $$ > {shlex.quote(str(pid_file))}\nsh -c "$1"\nexec sleep 60\n')
    hung.chmod(0o755)
    monkeypatch.setenv("TN_ASK_SPLIT", str(hung))
    monkeypatch.setattr(session, "GRACE", 0.3)
    rig.play(PICK)
    started = time.monotonic()
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and json.loads(out)["questions"][0]["selected"] == ["A new project"]
    assert time.monotonic() - started < 20
    with pytest.raises(ProcessLookupError):  # ended and reaped, not left behind
        os.kill(int(pid_file.read_text()), 0)


def test_the_status_wins_over_an_opener_that_fails_after_the_form_is_saved(rig, questions, capsys, monkeypatch,
                                                                           tmp_path):
    late = tmp_path / "late"
    late.write_text('#!/bin/sh\nsh -c "$1"\nexit 1\n')
    late.chmod(0o755)
    monkeypatch.setenv("TN_ASK_SPLIT", str(late))
    rig.play(PICK)
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and json.loads(out)["status"] == "sent"


def test_render_prints_the_form_and_opens_nothing(rig, questions, capsys):
    code, out, _ = run_ask("--render", str(questions), capsys=capsys)
    assert code == 0 and "## 1. Where does it live? (one)" in out and rig.opened() == 0


def test_parse_reads_a_form_that_was_left_filled(rig, questions, capsys, tmp_path):
    form = tmp_path / "left.md"
    form.write_text(formlib.render(SPEC).replace("- ( ) A new project", "- (x) A new project"))
    code, out, _ = run_ask("--parse", str(form), str(questions), capsys=capsys)
    result = json.loads(out)
    assert code == 0 and result["questions"][0]["selected"] == ["A new project"]


def test_parse_of_a_wrong_form_is_exit_3(rig, capsys, tmp_path):
    form = tmp_path / "wrong.md"
    form.write_text("## 1. q (one)\n- (x) a\n- (x) b\n")
    code, out, _ = run_ask("--parse", str(form), capsys=capsys)
    assert code == 3 and json.loads(out)["status"] == "invalid"


# ---- the tab reads idle while the form is open ----------------------------------------------------------------------

GUID = "3A9D040D-6AD5-4841-BE36-6B7051C3374F"


class FakeWrite:
    def __init__(self, log, status, hangs):
        self.log, self.status, self.hangs = log, status, hangs

    def wait(self, timeout=None):
        if self.hangs:
            self.hangs = False  # it lands once killed, as a killed process is reaped
            raise subprocess.TimeoutExpired("it2", timeout)
        return 0

    def kill(self):
        self.log.append(("killed", self.status))


class FakeIt2:
    """Stands in for `tab_status.spawn`: logs each write as (status, forms opened so far)."""

    def __init__(self, rig, hang=(), broken=False):
        self.rig, self.hang, self.broken = rig, set(hang), broken
        self.log, self.calls = [], []

    def __call__(self, argv, **kwargs):
        if self.broken:
            raise OSError("no such file: it2")
        status = argv[argv.index("--status") + 1]
        self.calls.append((argv, kwargs))
        self.log.append((status, self.rig.opened()))
        return FakeWrite(self.log, status, status in self.hang)

    def statuses(self):
        return [entry for entry in self.log if entry[0] != "killed"]


@pytest.fixture
def it2(rig, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("ITERM_SESSION_ID", f"w1t2p0:{GUID}")
    monkeypatch.setenv("ITERM2_COOKIE", "spent")
    fake = FakeIt2(rig)
    monkeypatch.setattr(tab_status, "spawn", fake)
    monkeypatch.setattr(tab_status, "it2", lambda env: "/fake/it2")
    return fake


def test_the_tab_reads_idle_before_the_form_opens_and_working_after_it_closes(rig, it2, questions, capsys):
    rig.play(PICK)
    code, _, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and it2.statuses() == [("idle", 0), ("working", 1)]


def test_the_writes_name_the_calling_session_and_copy_iterm2s_own(rig, it2, questions, capsys):
    rig.play(PICK)
    run_ask(str(questions), capsys=capsys)
    (idle, idle_kw), (working, working_kw) = it2.calls
    assert idle[:5] == ["/fake/it2", "session", "set-status", "--session", GUID]
    assert idle[5:] == list(tab_status.IDLE) and working[5:] == list(tab_status.WORKING)
    assert "--turn-open" not in idle  # the turn is still open: Claude waits on tn ask
    assert working[working.index("--expires-on") + 1] == "progress-end"  # an Esc after the form still ends on idle
    assert all("ITERM2_COOKIE" not in kw["env"] for kw in (idle_kw, working_kw))  # a spent cookie fails it2 silently
    assert idle_kw["stdout"] == subprocess.DEVNULL and idle_kw["stdin"] == subprocess.DEVNULL


TWO_PICKS = [["- ( ) A new project", "- (x) A new project"], ["- ( ) ★ Inside", "- (x) ★ Inside"]]  # stays wrong


@pytest.mark.parametrize("steps, code", [((PICK,), 0), (("cancel",), 1), ((TWO_PICKS, []), 3)],
                         ids=["sent", "cancelled", "invalid"])
def test_the_tab_reads_working_again_however_the_form_ends(rig, it2, questions, capsys, steps, code):
    rig.play(*steps)
    got, _, _ = run_ask(str(questions), capsys=capsys)
    assert got == code and [status for status, _ in it2.statuses()] == ["idle", "working"]


def test_the_tab_reads_working_again_when_the_opener_fails(rig, it2, questions, capsys, monkeypatch, tmp_path):
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nexit 9\n")
    broken.chmod(0o755)
    monkeypatch.setenv("TN_ASK_SPLIT", str(broken))
    code, _, _ = run_ask(str(questions), capsys=capsys)
    assert code == 2 and [status for status, _ in it2.statuses()] == ["idle", "working"]


def test_an_idle_write_still_running_when_the_form_closes_is_ended_before_working_starts(rig, it2, questions,
                                                                                          capsys):
    it2.hang = {"idle"}
    rig.play(PICK)
    run_ask(str(questions), capsys=capsys)
    assert [status for status, *_ in it2.log] == ["idle", "killed", "working"]


def test_a_write_that_fails_changes_nothing_in_the_answer(rig, it2, questions, capsys):
    it2.broken = True
    rig.play(PICK)
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and json.loads(out)["questions"][0]["selected"] == ["A new project"]


@pytest.mark.parametrize("unset, value", [("CLAUDECODE", None), ("ITERM_SESSION_ID", None),
                                          ("ITERM_SESSION_ID", "not-an-iterm2-id")],
                         ids=["not under Claude Code", "not in iTerm2", "a malformed id"])
def test_no_write_outside_a_claude_session_in_iterm2(rig, it2, questions, capsys, monkeypatch, unset, value):
    if value is None:
        monkeypatch.delenv(unset)
    else:
        monkeypatch.setenv(unset, value)
    rig.play(PICK)
    code, _, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and it2.log == []


def test_it2_is_found_on_path_then_in_the_app_bundle(tmp_path, monkeypatch):
    on_path = tmp_path / "bin" / "it2"
    on_path.parent.mkdir()
    on_path.write_text("#!/bin/sh\n")
    on_path.chmod(0o755)
    bundled = tmp_path / "iTerm.app" / "it2"
    monkeypatch.setattr(tab_status, "BUNDLED", str(bundled))
    assert tab_status.it2({"PATH": str(on_path.parent)}) == str(on_path)
    assert tab_status.it2({"PATH": str(tmp_path / "empty")}) is None
    bundled.parent.mkdir()
    bundled.write_text("#!/bin/sh\n")
    bundled.chmod(0o755)
    assert tab_status.it2({"PATH": str(tmp_path / "empty")}) == str(bundled)
    claude_in_iterm2 = {"CLAUDECODE": "1", "ITERM_SESSION_ID": f"w1t2p0:{GUID}", "PATH": str(tmp_path / "empty")}
    assert tab_status.command(claude_in_iterm2)[:5] == [str(bundled), "session", "set-status", "--session", GUID]
    monkeypatch.setattr(tab_status, "BUNDLED", str(tmp_path / "missing"))
    assert tab_status.command(claude_in_iterm2) is None  # no it2 anywhere: no write


def test_no_write_when_no_form_opens(rig, it2, questions, capsys, monkeypatch):
    monkeypatch.setenv("TN_ASK_AWAY_AFTER", "300")
    monkeypatch.setattr(hook, "idle_seconds", lambda: 301.0)
    assert run_ask(str(questions), capsys=capsys)[0] == 2
    assert run_ask("--render", str(questions), capsys=capsys)[0] == 0
    assert it2.log == []


# ---- pieces ---------------------------------------------------------------------------------------------------------


def test_pane_command_survives_spaces_and_quotes_in_paths(tmp_path):
    rc = tmp_path / "it's here" / "form.rc"
    rc.parent.mkdir()
    line = session.pane_command(["echo", "a b", "it's"], rc)
    assert subprocess.run(shlex.split(line), capture_output=True, text=True).stdout == "a b it's\n"
    assert rc.read_text().strip() == "0"


def test_editor_is_nvim_with_the_ftplugin_when_there_is_one(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "nvim").write_text("#!/bin/sh\n")
    (fake / "nvim").chmod(0o755)
    argv = session.editor_argv(tmp_path / "f.md", 12, {"PATH": str(fake)})
    assert argv[0] == str(fake / "nvim") and argv[-1] == str(tmp_path / "f.md") and "+12" in argv
    assert "set filetype=markdown.todonauta_ask" in argv
    assert any(str(session.NVIM_DIR) in part for part in argv)


def test_editor_falls_back_to_visual_then_editor_then_vi(tmp_path):
    form = tmp_path / "f.md"
    empty = {"PATH": str(tmp_path)}  # no nvim on it
    assert session.editor_argv(form, 1, {**empty, "VISUAL": "code -w", "EDITOR": "nano"}) == ["code", "-w", str(form)]
    assert session.editor_argv(form, 1, {**empty, "EDITOR": "nano"}) == ["nano", str(form)]
    assert session.editor_argv(form, 1, empty) == ["vi", str(form)]


def test_tn_ask_editor_wins_over_nvim(tmp_path):
    argv = session.editor_argv(tmp_path / "f.md", 1, {"TN_ASK_EDITOR": "my ed --flag", "PATH": os.environ["PATH"]})
    assert argv == ["my", "ed", "--flag", str(tmp_path / "f.md")]


def test_the_cursor_starts_on_the_first_option():
    assert session.first_option_line(formlib.render(SPEC)) == next(
        n for n, line in enumerate(formlib.render(SPEC).split("\n"), 1) if line.startswith("- ( )"))


def test_prune_removes_old_files_only(tmp_path):
    old, new = tmp_path / "old.md", tmp_path / "new.md"
    old.write_text("x")
    new.write_text("x")
    week_ago = time.time() - 8 * 86400
    os.utime(old, (week_ago, week_ago))
    session.prune(tmp_path)
    assert not old.exists() and new.exists()


def test_new_stem_never_reuses_a_name(tmp_path):
    first = session.new_stem(tmp_path)
    first.with_suffix(".json").write_text("{}")
    assert session.new_stem(tmp_path) != first


def test_state_dir_follows_the_environment(tmp_path):
    assert session.state_dir({"TN_ASK_DIR": str(tmp_path)}) == tmp_path
    assert session.state_dir({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "todonauta" / "ask"


# ---- the hook -------------------------------------------------------------------------------------------------------

HOOK_ENV = {"TN_ASK_SPLIT": "opener", "PATH": "/bin"}


def hook_event(spec=SPEC, tool="AskUserQuestion"):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": spec}


def decide(event=None, env=None, tmp_path=None, own="/usr/bin/tn", idle=lambda: 5.0):
    env = {**HOOK_ENV, **(env or {}), "TN_ASK_DIR": str(tmp_path / "state")}
    return hook.decide(event or hook_event(), env, own, idle)


def test_the_hook_denies_and_names_the_saved_questions(tmp_path):
    answer = decide(tmp_path=tmp_path)
    out = answer["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    saved = next((tmp_path / "state").glob("*.json"))
    assert json.loads(saved.read_text()) == SPEC
    reason = out["permissionDecisionReason"]
    assert f"tn ask {saved}" in reason and "ADR-013" in reason


def test_the_deny_says_a_timed_out_call_goes_to_the_background(tmp_path):
    # ADR-040: at the Bash timeout Claude Code backgrounds the call and notifies Claude, so the answers still arrive
    reason = decide(tmp_path=tmp_path)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "moves it to the background and notifies you" in reason
    assert "do not run `tn ask` again" in reason
    assert "--parse" not in reason and "read it later" not in reason


@pytest.mark.parametrize("event", [hook_event(tool="Bash"), hook_event(spec={"questions": []}),
                                   hook_event(spec={"questions": [{"question": "q", "options": [{"label": ""}]}]}),
                                   hook_event(spec=None)])
def test_the_hook_lets_other_calls_and_unrenderable_questions_through(event, tmp_path):
    assert decide(event, tmp_path=tmp_path) is None
    assert not (tmp_path / "state").exists()


def test_the_hook_steps_aside_when_the_user_says_off(tmp_path):
    assert decide(env={"TN_ASK": "off"}, tmp_path=tmp_path) is None


def test_the_hook_steps_aside_with_no_opener(tmp_path):
    assert decide(env={"TN_ASK_SPLIT": ""}, tmp_path=tmp_path) is None


def test_the_deny_names_the_running_tn_not_the_one_first_on_path(tmp_path):
    # PATH (HOOK_ENV's /bin) is not looked at: its first tn can be another program, and without one the form still works
    reason = decide(own="'/opt/my tn/tn'", tmp_path=tmp_path)["hookSpecificOutput"]["permissionDecisionReason"]
    saved = next((tmp_path / "state").glob("*.json"))
    assert f"    '/opt/my tn/tn' ask {saved}\n" in reason


def test_own_command_is_the_running_script_by_its_own_path_a_link_kept(tmp_path, monkeypatch):
    script = tmp_path / "tools" / "tn"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    link = tmp_path / "my bin" / "tn"
    link.parent.mkdir()
    link.symlink_to(script)
    assert session.own_command(str(link)) == shlex.quote(str(link))
    monkeypatch.chdir(link.parent)
    assert session.own_command("./tn") == shlex.quote(str(link))  # started by a relative path: made absolute


@pytest.mark.parametrize("argv0", ["/x/site-packages/todonauta/__main__.py", "-c", "", "/no/such/tn"])
def test_own_command_is_python_dash_m_when_not_started_as_a_script(argv0):
    assert session.own_command(argv0, "/py/bin/python3") == "/py/bin/python3 -m todonauta"


def test_the_hook_steps_aside_when_the_user_is_away_so_the_phone_can_answer(tmp_path):
    assert decide(idle=lambda: 301.0, tmp_path=tmp_path) is None
    assert decide(idle=lambda: 299.0, tmp_path=tmp_path) is not None


def test_the_away_limit_is_tunable_and_can_be_off(tmp_path):
    assert decide(env={"TN_ASK_AWAY_AFTER": "10"}, idle=lambda: 11.0, tmp_path=tmp_path) is None
    assert decide(env={"TN_ASK_AWAY_AFTER": "inf"}, idle=lambda: 99999.0, tmp_path=tmp_path) is not None
    assert hook.away_after({"TN_ASK_AWAY_AFTER": "soon"}) == hook.AWAY_AFTER


def test_the_hook_denies_when_the_idle_time_is_unknown(tmp_path):
    assert decide(idle=lambda: None, tmp_path=tmp_path) is not None  # no ioreg: assume he is there


def test_the_hook_prints_the_deny_json_and_exits_0(tmp_path, monkeypatch):
    monkeypatch.setenv("TN_ASK_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(hook, "idle_seconds", lambda: 1.0)
    out = io.StringIO()
    env = {**HOOK_ENV, "TN_ASK_DIR": str(tmp_path / "state")}
    assert hook.main(io.StringIO(json.dumps(hook_event())), out, env) == 0
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_hook_never_breaks_a_tool_call(tmp_path):
    out = io.StringIO()
    env = {**HOOK_ENV, "TN_ASK_DIR": str(tmp_path / "state")}
    assert hook.main(io.StringIO("this is not json"), out, env) == 0
    assert out.getvalue() == ""
    assert "Traceback" in (tmp_path / "state" / "hook.log").read_text()


@pytest.mark.parametrize("env, idle, why", [
    ({"TN_ASK": "off"}, None, "TN_ASK=off"),
    ({"TN_ASK_SPLIT": ""}, None, "TN_ASK_SPLIT is not set"),
    ({"TN_ASK_SPLIT": "/x/tn ask --open auto"}, None, "the built-in opener has no terminal here"),
    ({"TN_ASK_SPLIT": "/x/tn ask --open auto", "TMUX": "/tmp/tmux-1/default,1,0"}, None, "denied: sent"),
    ({}, lambda: 400.0, "the user is away (idle 400 s"),
    ({}, None, "denied: sent to the form"),
])
def test_the_hook_logs_one_line_saying_why(env, idle, why, tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "idle_seconds", idle or (lambda: 1.0))
    full = {**HOOK_ENV, **env, "TN_ASK_DIR": str(tmp_path / "state")}
    hook.main(io.StringIO(json.dumps(hook_event())), io.StringIO(), full)
    lines = (tmp_path / "state" / "hook.log").read_text().splitlines()
    assert len(lines) == 1 and why in lines[0]


def test_the_hook_lets_the_dialog_through_for_an_inherited_iterm2_id(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "idle_seconds", lambda: 1.0)
    monkeypatch.setattr(openers, "caller_ttys", lambda: [])  # a process no terminal started
    env = {**HOOK_ENV, "TN_ASK_SPLIT": "/x/tn ask --open auto", "TN_ASK_DIR": str(tmp_path / "state"),
           "ITERM_SESSION_ID": "w0t1p0:0F3C2E9A-1B2C-4D5E-8F90-123456789ABC"}
    out = io.StringIO()
    hook.main(io.StringIO(json.dumps(hook_event())), out, env)
    assert out.getvalue() == ""
    assert "no ancestor has a tty" in (tmp_path / "state" / "hook.log").read_text()


def test_the_hook_log_starts_again_when_it_grows(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "hook.log").write_text("x" * (hook.LOG_LIMIT + 1))
    hook.log({"TN_ASK_DIR": str(state)}, "fresh")
    assert (state / "hook.log").read_text().endswith("fresh\n") and (state / "hook.log.old").exists()


def test_the_hook_prunes_old_files(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    old = state / "old.json"
    old.write_text("{}")
    os.utime(old, (time.time() - 9 * 86400,) * 2)
    decide(tmp_path=tmp_path)
    assert not old.exists()


# ---- through the real command ---------------------------------------------------------------------------------------


def test_python_dash_m_todonauta_ask_end_to_end(rig, questions):
    rig.play(PICK)
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "todonauta", "ask", str(questions)], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["questions"][0]["selected"] == ["A new project"]


def test_tn_ask_help_does_not_load_the_picker():
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    code = ("import sys; from todonauta.cli import main; "
            "\ntry:\n main(['ask', '--help'])\nexcept SystemExit: pass\n"
            "bad = [m for m in ('click', 'iterm2', 'todonauta.todo') if m in sys.modules]\n"
            "print(bad)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    assert done.stdout.strip().endswith("[]"), done.stdout + done.stderr


def test_a_real_launcher_names_itself_in_the_hook_and_the_setup_with_a_foreign_tn_first_on_path(tmp_path):
    mine = tmp_path / "mine" / "tn"  # shaped like the launcher uv and pip write: a shebang to python, then the entry point
    mine.parent.mkdir()
    mine.write_text(f"#!{sys.executable}\nimport sys\nfrom todonauta.cli import main\nsys.exit(main())\n")
    mine.chmod(0o755)
    foreign = tmp_path / "foreign" / "tn"
    foreign.parent.mkdir()
    foreign.write_text("#!/bin/sh\necho another program\n")
    foreign.chmod(0o755)
    env = {**os.environ, "PYTHONPATH": str(SRC), "PATH": f"{foreign.parent}:{os.environ['PATH']}",
           "TN_ASK_DIR": str(tmp_path / "state"), "TN_ASK_SPLIT": "opener", "TN_ASK_AWAY_AFTER": "inf",
           "CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    env.pop("TN_ASK", None)
    done = subprocess.run([str(mine), "ask", "--hook"], input=json.dumps(hook_event()), capture_output=True, text=True,
                          env=env, timeout=60)
    assert f"\n    {mine} ask " in json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    done = subprocess.run([str(mine), "ask", "--setup", "--split", "opener"], capture_output=True, text=True, env=env,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    entry = json.loads((tmp_path / "claude" / "settings.json").read_text())["hooks"]["PreToolUse"][0]
    assert entry["hooks"][0]["command"] == f"{mine} ask --hook"


def test_the_hook_through_the_command_prints_json_on_stdin_events(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SRC), "TN_ASK_DIR": str(tmp_path / "state"), "TN_ASK": "off"}
    done = subprocess.run([sys.executable, "-m", "todonauta", "ask", "--hook"], input=json.dumps(hook_event()),
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and done.stdout == ""  # switched off: nothing printed, the dialog goes ahead


# ---- pictures: a question whose options are image files is ranked by the sorter, not the form ---------------------------

FAKE_SORTER = '''#!PYTHON
import json, os, sys
args = sys.argv[1:]
src, dst = args[-1], args[args.index("-o") + 1]
lines = open(src).read().splitlines()
with open(sys.argv[0] + ".log", "a") as log:
    log.write(json.dumps({"args": args[:-1], "lines": lines, "real": [os.path.realpath(line) for line in lines]}) + "\\n")
print("noise a sorter prints, which must not reach the answer")
mode = os.environ.get("FAKE_SORTER_MODE", "")
if mode == "fail":
    sys.exit(3)
if mode == "empty":  # the pane was closed before any answer
    sys.exit(0)
if mode == "foreign":
    lines = ["/somewhere/else.png"] + lines[1:]
if mode == "short":
    lines = lines[:1]
open(dst, "w").write("\\n".join(lines if mode in ("keep", "foreign", "short") else reversed(lines)) + "\\n")
'''


class Sorter:
    def __init__(self, tmp_path, monkeypatch, config=True):
        self.path = tmp_path / "bin" / "my-sorter"
        self.path.parent.mkdir()
        self.path.write_text(FAKE_SORTER.replace("PYTHON", sys.executable))
        self.path.chmod(0o755)
        self.config = tmp_path / "config" / "todonauta" / "config.toml"
        self.config.parent.mkdir(parents=True)
        if config:
            self.config.write_text(f'sorter = "{self.path}"\n')
        monkeypatch.delenv("FAKE_SORTER_MODE", raising=False)

    def calls(self):
        log = Path(f"{self.path}.log")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def sorter(rig, tmp_path, monkeypatch):
    return Sorter(tmp_path, monkeypatch)


class Pics:
    def __init__(self, tmp_path):
        self.dir = tmp_path / "pics"
        self.dir.mkdir()
        for name in ("a.png", "b.png", "c.jpg", "notes.txt"):
            (self.dir / name).write_bytes(b"not decoded: the sorter is a fake")
        self.a, self.b, self.c, self.notes = (self.dir / name for name in ("a.png", "b.png", "c.jpg", "notes.txt"))


@pytest.fixture
def pics(tmp_path):
    return Pics(tmp_path)


def pictures_question(*labels, **extra):
    return {"question": "Which logo?", "header": "Logo", "multiSelect": False,
            "options": [{"label": str(label), "description": "a picture"} for label in labels], **extra}


def ask_for(tmp_path, capsys, *questions, **spec):
    path = tmp_path / "pictures.json"
    path.write_text(json.dumps({"questions": list(questions), **spec}))
    return run_ask(str(path), capsys=capsys)


def test_a_question_of_pictures_is_ranked_by_the_sorter_and_not_the_form(rig, sorter, pics, tmp_path, capsys):
    code, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b, pics.c))
    assert code == 0
    answer = json.loads(out)  # the sorter's own stdout is not in it
    assert answer["status"] == "sent" and "form" not in answer and rig.opened() == 0
    (question,) = answer["questions"]
    assert question["ranking"] == [str(pics.c), str(pics.b), str(pics.a)]  # the fake sorter reverses
    assert question["selected"] == [str(pics.c)]
    assert (question["number"], question["kind"], question["compared"], question["unmarked"]) == (1, "one", True, False)
    assert "compared: true" in answer["read_me"]


def test_the_sorter_gets_image_format_a_result_file_and_absolute_paths_to_links(rig, sorter, pics, tmp_path, capsys):
    ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    (call,) = sorter.calls()
    assert call["args"][:3] == ["--format", "image", "-o"] and len(call["args"]) == 4
    assert [Path(line).name for line in call["lines"]] == ["a.png", "b.png"]
    assert all(os.path.isabs(line) for line in call["lines"])
    assert call["real"] == [str(pics.a.resolve()), str(pics.b.resolve())]  # links to the files, not the files
    assert not set(call["lines"]) & {str(pics.a), str(pics.b)}
    assert not any(Path(line).exists() for line in call["lines"])  # and gone after the question


def test_every_question_gets_links_of_its_own_so_a_sorter_with_a_memory_asks_again(rig, sorter, pics, tmp_path, capsys):
    ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    first, second = sorter.calls()
    assert first["lines"] != second["lines"] and first["real"] == second["real"]


def test_a_tilde_and_a_recommended_suffix_are_read_and_the_label_comes_back_as_sent(rig, sorter, pics, tmp_path, capsys,
                                                                                    monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    labels = ["~/pics/a.png (Recommended)", "~/pics/b.png"]
    code, out, _ = ask_for(tmp_path, capsys, pictures_question(*labels))
    assert code == 0 and json.loads(out)["questions"][0]["ranking"] == [labels[1], labels[0]]
    assert sorter.calls()[0]["real"] == [str(pics.a.resolve()), str(pics.b.resolve())]


def test_the_sorter_that_keeps_the_order_makes_the_first_option_the_choice(rig, sorter, pics, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SORTER_MODE", "keep")
    _, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert json.loads(out)["questions"][0]["selected"] == [str(pics.a)]


def test_two_questions_of_pictures_are_two_runs_of_the_sorter(rig, sorter, pics, tmp_path, capsys):
    _, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b), pictures_question(pics.b, pics.c))
    assert len(sorter.calls()) == 2 and rig.opened() == 0
    assert [(q["number"], q["selected"]) for q in json.loads(out)["questions"]] == [(1, [str(pics.b)]), (2, [str(pics.c)])]


@pytest.mark.parametrize("make", [
    lambda p: pictures_question(p.dir / "missing.png", p.b),
    lambda p: pictures_question(p.a, p.notes),
    lambda p: pictures_question(p.a),
    lambda p: pictures_question(p.a, p.b, multiSelect=True),
    lambda p: pictures_question(p.a, p.a),
    lambda p: pictures_question(p.a, "Neither"),
], ids=["missing file", "not an image", "one option", "multiSelect", "the same file twice", "a text option"])
def test_a_question_that_is_not_all_pictures_goes_to_the_form(make, rig, sorter, pics, tmp_path, capsys):
    rig.play("cancel")
    code, _, _ = ask_for(tmp_path, capsys, make(pics))
    assert code == 1 and rig.opened() == 1 and sorter.calls() == []


def test_with_no_sorter_the_pictures_stay_in_the_form_as_text_and_it_says_so(rig, tmp_path, monkeypatch, pics, capsys):
    Sorter(tmp_path, monkeypatch, config=False)
    rig.play("cancel")
    _, _, err = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert str(pics.a) in rig.seen(0)
    assert "config.toml sets no `sorter`" in err


def test_a_config_that_cannot_be_read_leaves_the_pictures_in_the_form_and_names_the_file(rig, sorter, pics, tmp_path, capsys):
    sorter.config.write_text("sorter = \n")
    rig.play("cancel")
    _, _, err = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert rig.opened() == 1 and sorter.calls() == [] and str(sorter.config) in err


def test_a_question_with_no_pictures_never_reads_config_toml(rig, sorter, tmp_path, capsys, questions):
    sorter.config.write_text("sorter = \n")
    rig.play(PICK)
    code, out, _ = run_ask(str(questions), capsys=capsys)
    assert code == 0 and json.loads(out)["questions"][0]["selected"] == ["A new project"]


def test_a_sorter_with_no_result_is_a_cancel_and_no_form_opens(rig, sorter, pics, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SORTER_MODE", "empty")
    code, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert code == 1 and json.loads(out)["status"] == "cancelled" and rig.opened() == 0


def test_a_cancelled_picture_question_stops_before_the_others(rig, sorter, pics, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SORTER_MODE", "empty")
    code, _, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b), SPEC["questions"][0])
    assert code == 1 and rig.opened() == 0


@pytest.mark.parametrize("mode, said", [("fail", "exited 3"), ("foreign", "are not the 2 pictures"),
                                         ("short", "are not the 2 pictures")])
def test_a_sorter_that_fails_or_answers_wrong_is_exit_2_and_says_why(mode, said, rig, sorter, pics, tmp_path, capsys,
                                                                     monkeypatch):
    monkeypatch.setenv("FAKE_SORTER_MODE", mode)
    code, out, err = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert code == 2 and out == "" and said in err and rig.opened() == 0


def test_a_sorter_that_cannot_run_is_exit_2(rig, sorter, pics, tmp_path, capsys):
    sorter.path.unlink()
    code, _, err = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b))
    assert code == 2 and "cannot run the sorter" in err


def test_pictures_and_a_text_question_get_the_sorter_and_one_form_numbered_as_asked(rig, sorter, pics, tmp_path, capsys):
    rig.play([["- ( ) A new project", "- (x) A new project"]])
    code, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b), SPEC["questions"][0],
                           context="Some context")
    assert code == 0
    answer = json.loads(out)
    shown = rig.seen(0)  # the form has the text question only, which it numbers 1, and keeps the context
    assert "## 1. Where does it live?" in shown and "Which logo?" not in shown and "Some context" in shown
    first, second = answer["questions"]
    assert (first["number"], first["compared"], first["selected"]) == (1, True, [str(pics.b)])
    assert (second["number"], second["selected"], "compared" in second) == (2, ["A new project"], False)
    assert "form" in answer and "compared: true" in answer["read_me"] and "`ranking`" in answer["read_me"]


def test_a_text_question_first_and_pictures_second_are_numbered_as_asked(rig, sorter, pics, tmp_path, capsys):
    rig.play([["- ( ) A new project", "- (x) A new project"]])
    _, out, _ = ask_for(tmp_path, capsys, SPEC["questions"][0], pictures_question(pics.a, pics.b))
    assert [(q["number"], q["selected"]) for q in json.loads(out)["questions"]] == [(1, ["A new project"]), (2, [str(pics.b)])]


def test_a_form_left_unmarked_next_to_pictures_keeps_its_number(rig, sorter, pics, tmp_path, capsys):
    rig.play([])
    _, out, _ = ask_for(tmp_path, capsys, pictures_question(pics.a, pics.b), SPEC["questions"][0])
    second = json.loads(out)["questions"][1]
    assert second["number"] == 2 and second["unmarked"] is True


def test_the_hook_sends_a_question_of_pictures_to_tn_ask_which_runs_the_sorter(rig, sorter, pics, tmp_path, capsys):
    spec = {"questions": [pictures_question(pics.a, pics.b)]}
    out = decide(hook_event(spec), tmp_path=tmp_path)["hookSpecificOutput"]
    saved = next((tmp_path / "state").glob("*.json"))
    assert out["permissionDecision"] == "deny" and f"tn ask {saved}" in out["permissionDecisionReason"]
    code, printed, _ = run_ask(str(saved), capsys=capsys)
    assert code == 0 and json.loads(printed)["questions"][0]["compared"] is True
    assert len(sorter.calls()) == 1 and rig.opened() == 0
