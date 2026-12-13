"""The response form's format and its parser (ADR-013, ADR-040): render, parse, and every way a form can be wrong."""

import json

import pytest

from todonauta.ask.form import FormError, check_spec, parse, render, with_banner

SPEC = {
    "context": "The last reply, trimmed.\n## 9. this heading must stay prose",
    "questions": [
        {"question": "Where does it live?", "header": "Home", "multiSelect": False, "options": [
            {"label": "A new folder (Recommended)", "description": "own list and ADRs"},
            {"label": "Inside the picker's repo", "description": "next to `tn`"},
            {"label": "In ~/bin"},
        ]},
        {"question": "Which\ntasks?", "header": "Tasks", "multiSelect": True, "options": [
            {"label": "Parser"}, {"label": "Hook", "recommended": True}, {"label": "Rule"},
        ]},
    ],
}


def marked(form: str, *needles: str) -> str:
    """The form with the box of each line that holds a needle marked (`( )` becomes `(x)`, `[ ]` becomes `[x]`)."""
    out = []
    for line in form.split("\n"):
        if any(needle in line for needle in needles):
            line = line.replace("( )", "(x)").replace("[ ]", "[x]")
        out.append(line)
    return "\n".join(out)


def answers(form: str, spec=SPEC):
    return {a["number"]: a for a in parse(form, spec)["questions"]}


# ---- render

def test_render_is_the_documented_shape():
    form = render(SPEC)
    assert "\\## 9. this heading must stay prose" in form  # a `#` line of the context never starts a section
    assert form.count("\nNotes:\n") == 2
    lines = [line for line in form.split("\n") if line.startswith("- ") or line.startswith("## ")]
    assert lines == [
        "## Context",
        "## 1. Where does it live? (one)",
        "- ( ) ★ A new folder — own list and ADRs",
        "- ( ) Inside the picker's repo — next to `tn`",
        "- ( ) In ~/bin",
        "## 2. Which tasks? (any)",
        "- [ ] Parser",
        "- [ ] ★ Hook",
        "- [ ] Rule",
    ]


def test_render_emits_the_exact_box_the_nvim_config_matches():
    # `mark_choice` in the live nvim config reads `^\s*[-*+] (.)` after the bullet; a form that drifts from it breaks `,mtx`.
    for line in render(SPEC).split("\n"):
        if line.startswith("- "):
            assert line[2:5] in ("( )", "[ ]")


def test_render_of_a_bare_list_of_questions():
    form = render([{"question": "Yes?", "options": [{"label": "Yes"}, {"label": "No"}]}])
    assert "## 1. Yes? (one)" in form and "- ( ) Yes\n- ( ) No" in form


# ---- round trip and marks

def test_an_untouched_form_is_all_unmarked_in_the_senders_order():
    out = parse(render(SPEC), SPEC)["questions"]
    assert [(a["number"], a["unmarked"], a["selected"]) for a in out] == [(1, True, []), (2, True, [])]
    assert out[0]["ranking"] == ["A new folder (Recommended)", "Inside the picker's repo", "In ~/bin"]
    assert out[0]["added"] == [] and out[0]["notes"] == ""
    assert out[0]["question"] == "Where does it live?" and out[0]["header"] == "Home" and out[0]["kind"] == "one"
    assert out[1]["question"] == "Which tasks?" and out[1]["kind"] == "any"


def test_the_answer_carries_the_senders_label_verbatim():
    a = answers(marked(render(SPEC), "A new folder"))
    assert a[1]["selected"] == ["A new folder (Recommended)"] and not a[1]["unmarked"]


def test_any_lists_the_marks_in_the_order_of_the_file():
    form = render(SPEC)
    lines = form.split("\n")
    i, j = lines.index("- [ ] Parser"), lines.index("- [ ] Rule")
    lines[i], lines[j] = lines[j], lines[i]  # Rule is now above Parser: a preference
    a = answers(marked("\n".join(lines), "Parser", "Rule"))
    assert a[2]["selected"] == ["Rule", "Parser"]
    assert a[2]["ranking"] == ["Rule", "Hook", "Parser"]


def test_reordering_a_one_question_ranks_the_fallbacks():
    lines = render(SPEC).split("\n")
    i = lines.index("- ( ) In ~/bin")
    lines.insert(lines.index("- ( ) ★ A new folder — own list and ADRs"), lines.pop(i))
    a = answers(marked("\n".join(lines), "In ~/bin"))
    assert a[1]["selected"] == ["In ~/bin"]
    assert a[1]["ranking"] == ["In ~/bin", "A new folder (Recommended)", "Inside the picker's repo"]


def test_x_and_capital_x_and_other_bullets_mark():
    form = "## 1. Q (one)\n\n* (X) a\n+ ( ) b\n"
    assert parse(form)["questions"][0]["selected"] == ["a"]


def test_a_description_the_user_edited_still_matches_the_option():
    form = render(SPEC).replace("own list and ADRs", "own list, ADRs and more words")
    assert answers(marked(form, "A new folder"))[1]["selected"] == ["A new folder (Recommended)"]


def test_a_label_that_is_a_prefix_of_another_matches_the_longest():
    spec = [{"question": "Q", "options": [{"label": "Yes"}, {"label": "Yes — with caveats", "description": "d"}]}]
    form = marked(render(spec), "with caveats")
    assert parse(form, spec)["questions"][0]["selected"] == ["Yes — with caveats"]


def test_a_line_of_his_own_is_added_and_can_be_marked():
    form = render(SPEC).replace("- ( ) In ~/bin", "- ( ) In ~/bin\n- (x) A sixth idea — with a reason")
    a = answers(form)[1]
    assert a["selected"] == ["A sixth idea"] and a["added"] == ["A sixth idea"]
    assert a["ranking"][-1] == "A sixth idea"


def test_a_duplicated_line_counts_once():
    form = render(SPEC).replace("- [ ] Rule", "- [x] Rule\n- [x] Rule")
    assert answers(form)[2]["selected"] == ["Rule"] and answers(form)[2]["ranking"].count("Rule") == 1


# ---- notes, comments, prose

def test_notes_run_to_the_next_heading_and_keep_their_lines():
    form = render(SPEC).replace("Notes:\n\n## 2.", "Notes: first line\nsecond line\n\n- [x] not an option, a note\n\n## 2.", 1)
    a = answers(form)
    assert a[1]["notes"] == "first line\nsecond line\n\n- [x] not an option, a note"
    assert a[1]["selected"] == [] and a[2]["notes"] == ""


def test_comments_are_ignored_even_over_several_lines_and_keep_line_numbers():
    form = render(SPEC).replace("- ( ) In ~/bin", "<!-- a\nmulti-line\ncomment - ( ) x -->\n- (?) In ~/bin")
    with pytest.raises(FormError) as bad:
        parse(form, SPEC)
    lines = form.split("\n")
    (error,) = bad.value.errors
    n = int(error.split(":")[0].removeprefix("line "))
    assert "In ~/bin" in lines[n - 1]  # the number is the file's, not the comment-stripped text's


def test_prose_and_odd_bullets_are_left_alone():
    form = render(SPEC).replace("- ( ) In ~/bin", "Some prose.\n- (maybe) not an option\n- [link](http://x) neither\n- ( ) In ~/bin")
    a = answers(form)[1]
    assert a["ranking"] == ["A new folder (Recommended)", "Inside the picker's repo", "In ~/bin"]


def test_headings_that_are_not_questions_end_a_section():
    form = render(SPEC) + "\n## Appendix\n\n- (x) not a choice of any question\n"
    assert answers(form)[2]["selected"] == []


def test_a_question_deleted_from_the_form_is_reported_missing_and_unmarked():
    form = render(SPEC).split("## 2.")[0]
    a = answers(form)
    assert a[2]["unmarked"] and a[2]["missing"] and a[2]["ranking"] == ["Parser", "Hook", "Rule"]


# ---- what it refuses

def errors_of(form, spec=SPEC):
    with pytest.raises(FormError) as bad:
        parse(form, spec)
    return bad.value.errors


def test_two_marks_in_a_one_group_are_refused_with_their_lines():
    form = marked(render(SPEC), "A new folder", "In ~/bin")
    (error,) = errors_of(form)
    assert "question 1 takes one" in error and error.startswith("line ")
    lines = form.split("\n")
    first = next(n for n, line in enumerate(lines, 1) if "A new folder" in line)
    last = next(n for n, line in enumerate(lines, 1) if "In ~/bin" in line)
    assert f"{first}, {last}" in error


@pytest.mark.parametrize("mark, why", [("(★)", "the mark is `★`"), ("(?)", "the mark is `?`"), ("(x]", "mixes brackets")])
def test_a_mark_that_is_not_x_is_refused(mark, why):
    (error,) = errors_of(render(SPEC).replace("( ) In ~/bin", f"{mark} In ~/bin"))
    assert why in error


def test_boxes_that_clash_with_the_heading_are_refused():
    (error,) = errors_of("## 1. Q (one)\n\n- [x] a\n- [ ] b\n", None)
    assert "question 1 has [ ] options but its heading says (one)" in error


def test_boxes_that_clash_with_how_the_question_was_asked_are_refused():
    form = render(SPEC).replace("- [ ] Parser", "- ( ) Parser").replace("- [ ] ★ Hook", "- ( ) ★ Hook")
    form = form.replace("- [ ] Rule", "- ( ) Rule").replace("(any)", "(one)")
    heading = form.split("\n").index("## 2. Which tasks? (one)") + 1
    assert errors_of(form) == [f"line {heading}: question 2 has ( ) options but it was asked as (any)"]


def test_a_group_that_mixes_parens_and_boxes_is_refused():
    form = "## 1. Q\n\n- ( ) a\n- [ ] b\n"
    assert "mixes `( )` and `[ ]`" in errors_of(form, None)[0]


def test_numbers_must_be_unique_and_asked():
    form = render(SPEC).replace("## 2. Which", "## 1. Which")
    assert any("question 1 appears twice" in e for e in errors_of(form))
    form = render(SPEC).replace("## 2. Which", "## 7. Which")
    assert any("question 7 was not asked" in e for e in errors_of(form))


def test_every_problem_is_listed_at_once():
    form = render(SPEC).replace("( ) In ~/bin", "(?) In ~/bin").replace("- [ ] Rule", "- [z] Rule")
    assert len(errors_of(form)) == 2


def test_an_empty_option_is_refused():
    assert "an option with no text" in errors_of("## 1. Q\n\n- ( ) \n", None)[0]


@pytest.mark.parametrize("spec", [{}, {"questions": []}, "x", [{"question": ""}], [{"question": "Q", "options": [{"label": " "}]}],
                                  [{"question": "Q", "options": "yes"}]])
def test_a_spec_that_is_not_questions_is_refused(spec):
    with pytest.raises(FormError):
        check_spec(spec)


# ---- without the sender's questions, and a form sent back

def test_without_the_questions_the_label_is_the_text_before_the_dash():
    form = "## 1. Where? (one)\n\n- (x) ★ Inside — next to the picker\n- ( ) Elsewhere\n\nNotes: hi\n"
    (a,) = parse(form)["questions"]
    assert (a["number"], a["question"], a["kind"], a["selected"], a["ranking"], a["notes"]) == (
        1, "Where?", "one", ["Inside"], ["Inside", "Elsewhere"], "hi")


def test_with_banner_lists_the_errors_and_shifts_the_numbers_to_the_file_it_makes():
    form = marked(render(SPEC), "A new folder", "In ~/bin")
    errors = errors_of(form)
    sent_back = with_banner(form, errors)
    shown = sent_back.split("-->\n")[0]
    assert "this form has problems" in shown
    n = int(errors[0].split(":")[0].removeprefix("line "))
    assert f"line {n + len(errors) + 2}" in shown
    assert "takes one" in errors_of(sent_back)[0]  # the comment is ignored, the error is still there
    again = with_banner(sent_back, errors)
    assert again.count("this form has problems") == 1  # a second banner replaces the first


def test_the_first_hand_made_form_still_parses():
    """The form of ADR-013's evidence (2026-12-02), made by hand: ★ after the mark, `[ ]` tasks, a line of his own."""
    form = """# Response form: where "response tui" goes next

<!-- Mark with an x. -->

## 80/20 (my last reply, trimmed)

- 🧑‍💻 Result: an nvim form is a better first version than a TUI.

## 1. Where does the first version live? (one)

- ( ) ★ A new project folder (own TODO.md and ADRs; generic, so it can go public later)
- (x) Inside the picker's repo (`tn ask`, next to the picker and the list)
- ( ) In `~/bin` next to the phone bridge (personal, fastest)

Notes:

## 4. Tasks to add to TODO.md (any)

- [x] ★ response form: define the markdown format (`( )`, `[ ]`, order, notes) and a parser that validates it
- [x] response form: PreToolUse hook that sends `AskUserQuestion` to the form
- [ ] ,mtx should now support marking - ( ) choices

Notes:

This looks cool
"""
    out = parse(form)["questions"]
    assert [a["number"] for a in out] == [1, 4]
    assert out[0]["selected"] == ["Inside the picker's repo (`tn ask`, next to the picker and the list)"]
    assert out[1]["kind"] == "any" and len(out[1]["selected"]) == 2 and out[1]["notes"] == "This looks cool"
    assert out[1]["ranking"][-1] == ",mtx should now support marking - ( ) choices"
    json.dumps(out)  # plain data: it goes to Claude as JSON
