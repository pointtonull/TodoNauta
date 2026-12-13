"""`tn stats` (`todonauta.stats`): the session-length report of ADR-039, on small synthetic transcripts that each pin one
definition. The real transcripts are the user's own, so nothing here reads them."""

import io
import json
import re
from datetime import date, datetime, timezone

import pytest

from todonauta import cli, stats
from todonauta.todo import PROMPT_START

HANDOVER = f"{PROMPT_START}. It is already started ([-]), so don't start it again:\n\n- [-] stats: write the report"


def at(minute, hour=12, day=10):
    return f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00.000Z"


def user(text, stamp, **extra):
    return {"type": "user", "timestamp": stamp, "entrypoint": "cli", "isSidechain": False,
            "message": {"role": "user", "content": text}, **extra}


def tool_result(stamp):
    content = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
    return {"type": "user", "timestamp": stamp, "entrypoint": "cli", "message": {"role": "user", "content": content}}


def assistant(ident, stamp, *commands, context=50_000, model="claude-sonnet-5-5", **extra):
    blocks = [{"type": "text", "text": "ok"}] + [
        {"type": "tool_use", "name": "Bash", "id": f"b{i}", "input": {"command": command}} for i, command in enumerate(commands)
    ]
    usage = {"input_tokens": 3, "cache_read_input_tokens": context - 3, "cache_creation_input_tokens": 0, "output_tokens": 9}
    return {"type": "assistant", "timestamp": stamp, "entrypoint": "cli", "isSidechain": False,
            "message": {"id": ident, "model": model, "role": "assistant", "content": blocks, "usage": usage}, **extra}


def boundary(stamp, tokens=170_000):
    return {"type": "system", "subtype": "compact_boundary", "timestamp": stamp, "compactMetadata": {"preTokens": tokens}}


def transcript(tmp_path, lines, name="s1", project="proj", spaced=False):
    folder = tmp_path / project
    folder.mkdir(exist_ok=True)
    path = folder / f"{name}.jsonl"
    separators = (", ", ": ") if spaced else (",", ":")
    path.write_text("\n".join(json.dumps(line, separators=separators) for line in lines) + "\n", encoding="utf-8")
    return path


def read(tmp_path, lines, **kw):
    return stats.read_session(transcript(tmp_path, lines, **kw))


# ---- the reader: one definition each --------------------------------------------------------------------------------


def test_a_tool_result_a_meta_line_hook_text_and_a_summary_are_not_typed_prompts(tmp_path):
    record = read(tmp_path, [
        user("first", at(0)),
        assistant("m1", at(1)),
        tool_result(at(2)),
        user("caveat", at(3), isMeta=True),
        user("<system-reminder>hook text</system-reminder>", at(4)),
        user("This session is being continued from a previous conversation", at(5), isCompactSummary=True),
        user("second", at(6)),
    ])
    assert record.prompts == 2
    assert record.first_prompt == "first"


def test_a_prompt_with_an_image_is_typed_text_blocks_joined(tmp_path):
    blocks = [{"type": "image", "source": {}}, {"type": "text", "text": "look at this"}]
    record = read(tmp_path, [user(blocks, at(0)), assistant("m1", at(1))])
    assert (record.prompts, record.first_prompt) == (1, "look at this")


def test_the_lines_of_one_assistant_message_are_one_turn(tmp_path):
    record = read(tmp_path, [user("go", at(0)), assistant("m1", at(1)), assistant("m1", at(1)), assistant("m2", at(2))])
    assert record.turns == 2


def test_a_sidechain_line_and_a_synthetic_message_are_no_turn_and_no_prompt(tmp_path):
    record = read(tmp_path, [
        user("go", at(0)),
        assistant("m1", at(1)),
        assistant("m2", at(2), isSidechain=True),
        user("child prompt", at(3), isSidechain=True),
        assistant("m3", at(4), model="<synthetic>"),
    ])
    assert (record.turns, record.prompts) == (1, 1)


def test_a_compact_boundary_is_a_compaction_with_its_context(tmp_path):
    record = read(tmp_path, [user("go", at(0)), assistant("m1", at(1)), boundary(at(2), 168_000), assistant("m2", at(3))])
    assert (record.compactions, record.compact_points) == (1, [168_000])


def test_active_minutes_skip_a_silence_over_ten_minutes(tmp_path):
    record = read(tmp_path, [
        user("go", at(0)),
        assistant("m1", at(4)),  # 4 active minutes
        user("later", at(5, hour=14)),  # two hours of silence: left out
        assistant("m2", at(10, hour=14)),  # 5 active minutes
    ])
    assert record.active_minutes == pytest.approx(9)
    assert record.started == datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def test_the_context_of_a_turn_is_input_plus_cache_read_plus_cache_creation(tmp_path):
    first = assistant("m1", at(1), context=50_000)
    first["message"]["usage"] = {"input_tokens": 10, "cache_read_input_tokens": 40_000, "cache_creation_input_tokens": 5_000}
    record = read(tmp_path, [user("go", at(0)), first, assistant("m2", at(2), context=80_000)])
    assert (record.start_context, record.end_context) == (45_010, 80_000)


def test_the_model_is_the_one_with_most_turns(tmp_path):
    record = read(tmp_path, [
        user("go", at(0)), assistant("m1", at(1), model="claude-opus-5-5"),
        assistant("m2", at(2)), assistant("m3", at(3)),
    ])
    assert record.model == "claude-sonnet-5-5"


def test_a_claude_p_run_is_not_interactive(tmp_path):
    line = user("go", at(0))
    line["entrypoint"] = "sdk-cli"
    assert not read(tmp_path, [line, assistant("m1", at(1), entrypoint="sdk-cli")]).interactive
    assert read(tmp_path, [user("go", at(0)), assistant("m1", at(1))], name="s2").interactive


def test_a_session_that_opens_with_a_compaction_summary_is_a_continuation(tmp_path):
    summary = user("This session is being continued from a previous conversation", at(0), isCompactSummary=True)
    record = read(tmp_path, [summary, user("go on", at(1)), assistant("m1", at(2))])
    assert record.continued
    assert not read(tmp_path, [user("go", at(0))], name="s2").continued


def test_the_reader_does_not_depend_on_the_json_spacing(tmp_path):
    lines = [user("go", at(0)), assistant("m1", at(1)), boundary(at(2))]
    assert read(tmp_path, lines, spaced=True).compactions == 1
    assert read(tmp_path, lines, spaced=True, name="s2").turns == 1


def test_a_line_that_is_not_json_is_skipped(tmp_path):
    path = transcript(tmp_path, [user("go", at(0)), assistant("m1", at(1))])
    path.write_text(path.read_text() + '{"type":"user", broken\n', encoding="utf-8")
    assert stats.read_session(path).turns == 1


# ---- the `s.todo` verbs ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command, verb", [
    ('s.todo done "x"', "done"),
    ("cd /p && s.todo start 2", "start"),
    ('PTODO_SIMILAR=off s.todo add "area: x"', "add"),
    ("tn todo done 1", "done"),
    ("todonauta todo add 'a: b'", "add"),
    ("s.todo head\ns.todo done", "done"),
])
def test_a_todo_verb_is_counted_from_a_bash_command(tmp_path, command, verb):
    record = read(tmp_path, [user("go", at(0)), assistant("m1", at(1), command)])
    assert record.todo_verbs[verb] == 1


@pytest.mark.parametrize("command", [
    'git commit -m "s.todo done: x"',
    'echo "run s.todo add later"',
    "s.todo head",
    "grep -rn 's.todo start' docs",
])
def test_a_mention_is_not_a_todo_verb(tmp_path, command):
    assert not read(tmp_path, [user("go", at(0)), assistant("m1", at(1), command)]).todo_verbs


def test_the_turns_and_prompts_after_the_first_done_are_counted(tmp_path):
    record = read(tmp_path, [
        user("go", at(0)),
        assistant("m1", at(1), "s.todo done"),
        assistant("m1", at(1)),  # another block of the same message: no new turn
        assistant("m2", at(2)),
        assistant("m3", at(3)),
        user("one more thing", at(4)),
    ])
    assert (record.turns_after_done, record.prompt_after_done) == (2, True)


def test_a_session_that_never_ran_done_has_no_turns_after_it(tmp_path):
    record = read(tmp_path, [user("go", at(0)), assistant("m1", at(1)), user("more", at(2))])
    assert (record.turns_after_done, record.prompt_after_done) == (None, False)


# ---- the groups -----------------------------------------------------------------------------------------------------


def make(tmp_path, name, first, turns=3, day=10, **kw):
    lines = [user(first, at(0, day=day))] + [assistant(f"{name}-{i}", at(i + 1, day=day), **kw) for i in range(turns)]
    return stats.read_session(transcript(tmp_path, lines, name=name))


def test_a_hand_over_starts_with_the_prompt_start_every_other_session_is_free_form(tmp_path):
    assert make(tmp_path, "a", HANDOVER).handover
    assert not make(tmp_path, "b", "fix the bug").handover
    assert not make(tmp_path, "c", f"please {PROMPT_START}").handover


def test_select_says_what_it_left_out(tmp_path):
    p = make(tmp_path, "p", "free")
    sdk = stats.read_session(transcript(tmp_path, [{**user("x", at(0)), "entrypoint": "sdk-cli"}], name="sdk"))
    none = stats.read_session(transcript(tmp_path, [user("<hook>", at(0))], name="none"))
    old = make(tmp_path, "old", "free", day=1)
    other = make(tmp_path, "other", "free", model="claude-opus-5-5")
    kept, left_out = stats.select([p, sdk, none, old, other], since=date(2026, 12, 5), model="sonnet")
    assert kept == [p]
    assert dict(left_out) == {"not interactive (claude -p)": 1, "no typed prompt": 1, "outside the dates": 1, "other model": 1}


def test_the_dates_are_inclusive(tmp_path):
    day = make(tmp_path, "d", "free", day=10)
    assert stats.select([day], since=date(2026, 12, 10), until=date(2026, 12, 10))[0] == [day]
    assert stats.select([day], since=date(2026, 12, 11))[0] == []


def test_percentile_is_the_nearest_rank():
    assert [stats.percentile(range(1, 11), p) for p in (10, 50, 90, 100)] == [1, 5, 9, 10]
    assert stats.percentile([], 50) is None
    assert stats.percentile([7], 90) == 7


# ---- the report -----------------------------------------------------------------------------------------------------


def corpus(tmp_path):
    records = [make(tmp_path, f"h{i}", HANDOVER, turns=2 + i) for i in range(4)]
    records.append(make(tmp_path, "f0", "a question", turns=6))
    boundary_session = [user(HANDOVER, at(0)), assistant("c1", at(1)), boundary(at(2)), assistant("c2", at(3), "s.todo done"), assistant("c3", at(4))]
    records.append(stats.read_session(transcript(tmp_path, boundary_session, name="c")))
    return records


def test_the_report_has_a_column_for_each_group_and_every_section(tmp_path):
    text = stats.report(corpus(tmp_path))
    for part in ("free-form", "hand-over", "Length", "By month", "Hand-over rules", "Context", "Longest hand-overs"):
        assert part in text
    sessions = next(line for line in text.splitlines() if line.startswith("sessions"))
    assert sessions.split() == ["sessions", "1", "5"]
    assert "2026-12" in text
    assert "stats: write the report" in text  # the longest hand-over's task


def test_the_hand_over_rules_count_the_verbs(tmp_path):
    text = stats.handover_section([r for r in corpus(tmp_path) if r.handover])
    rules = dict(re.split(r"\s{2,}", line.strip()) for line in text.splitlines())
    assert rules["ran `done`"] == "1 of 5"
    assert rules["closed without `done`"] == "4 of 5"
    assert rules["ran `add` at least once (side work parked)"] == "0 of 5"
    assert rules["turns after the first `done`, p50"] == "1"
    assert rules["distinct hand-over prompts"] == "1"  # all five carry the same task
    assert rules["... handed over more than once"] == "1"


def test_the_report_names_what_was_left_out_and_the_window(tmp_path):
    text = stats.report(corpus(tmp_path), {"outside the dates": 4}, since=date(2026, 12, 1))
    assert "since 2026-12-01" in text
    assert "Left out: 4 outside the dates" in text


def test_every_line_of_the_report_fits_80_columns(tmp_path):
    assert [line for line in stats.report(corpus(tmp_path)).splitlines() if len(line) > 80] == []


# ---- the command ----------------------------------------------------------------------------------------------------


def test_main_reads_a_folder_and_prints_the_report(tmp_path):
    corpus(tmp_path)
    out = io.StringIO()
    assert stats.main(["--dir", str(tmp_path), "--since", "2026-12-01"], out=out) == 0
    assert "tn stats: how long sessions run (6 sessions, since 2026-12-01)" in out.getvalue()


def test_main_with_no_session_says_so_and_fails(tmp_path, capsys):
    (tmp_path / "proj").mkdir()
    assert stats.main(["--dir", str(tmp_path)]) == 1
    assert "no session to report on among 0 transcripts" in capsys.readouterr().err


def test_main_with_no_folder_says_so_and_fails(tmp_path, capsys):
    assert stats.main(["--dir", str(tmp_path / "missing")]) == 1
    assert "no transcripts folder" in capsys.readouterr().err


def test_the_folder_defaults_to_claude_codes_and_follows_claude_config_dir(tmp_path):
    assert stats.projects_dir({"CLAUDE_CONFIG_DIR": str(tmp_path)}) == tmp_path / "projects"
    assert stats.projects_dir({}).parts[-2:] == (".claude", "projects")


def test_a_bad_date_is_refused_with_the_format(capsys):
    with pytest.raises(SystemExit) as stop:
        stats.main(["--since", "yesterday"])
    assert stop.value.code == 2
    assert "YYYY-MM-DD" in capsys.readouterr().err


def test_tn_stats_runs_through_the_cli(tmp_path, capsys):
    transcript(tmp_path, [user(HANDOVER, at(0)), assistant("m1", at(1))])
    assert cli.main(["stats", "--dir", str(tmp_path)]) == 0
    assert "hand-over" in capsys.readouterr().out
