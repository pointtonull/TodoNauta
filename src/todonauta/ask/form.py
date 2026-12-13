"""The response form: AskUserQuestion-shaped JSON as a markdown file to edit, and the file read back (ADR-013, ADR-040).

A form is plain markdown, made for nvim and editable anywhere:

    <!-- comments are ignored: instructions, and the errors of a form that was sent back -->

    ## Context                          a heading that is not `## <n>. ...` is context: ignored

    ## 1. Where does it live? (one)     `## <n>. <question> (one|any)`: one section per decision
    - ( ) ★ Inside TodoNauta — next to the picker        `( )` pick ONE, `★` is the sender's recommendation
    - (x) A new project                                  `x` marks; the text after ` — ` is a description
    - ( ) In ~/bin

    Notes: anything, up to the next heading

    ## 2. Which tasks? (any)
    - [x] first                         `[ ]` pick any number
    - [ ] second

The order of the option lines is the answer's preference, top first: the reader falls back down the list when the top one
fails. A line the user adds is his own option; a question with no mark is "your call, say what you took".

`parse` returns the answers and raises `FormError` (with every problem, by line) for a form it cannot trust: two marks in
a `( )` group, a `[ ]` box in a `(one)` question, a mark that is not `x`, a number twice, a number the sender never asked.
A line that is no option (prose) is left alone. Stdlib only.
"""

from __future__ import annotations

import re

RECOMMENDED = "★"
DASH = " — "  # label and description share one line, so moving the line (`ddp`) moves both
KIND_BRACKETS = {"one": "()", "any": "[]"}
BOX = {"one": "( )", "any": "[ ]"}
BRACKET_KIND = {"(": "one", "[": "any"}

ANY_HEADING = re.compile(r"^#{1,6}\s")
QUESTION_HEADING = re.compile(r"^##\s+(\d+)\.\s+(.*\S)\s*$")
KIND_SUFFIX = re.compile(r"\s*\((one|any)\)\s*$")
# An option-looking line: a bullet, then `( )`, `(x)`, `[ ]`, `[x]` or a near miss with at most two characters inside,
# so `(  )` and `(★)` are read (and the second refused) instead of silently becoming prose. `(maybe) idea` is prose.
OPTION = re.compile(r"^\s*[-*+]\s+([(\[])([^)\]]{0,2})([)\]])\s?(.*)$")
NOTES = re.compile(r"^\s*notes:\s?(.*)$", re.IGNORECASE)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
RECOMMENDED_SUFFIX = re.compile(r"\s*\(recommended\)\s*$", re.IGNORECASE)  # AskUserQuestion's way to say it
BANNER = re.compile(r"\A<!-- tn ask: .*?-->\n", re.DOTALL)

HELP = (
    "<!-- tn ask: put an x on your choice (in nvim, Enter on a line toggles it). ( ) pick ONE, [ ] pick any, "
    f"{RECOMMENDED} is the recommendation.\n"
    "     Move a line to rank it: top is your first choice, so the options below are the fallbacks. "
    "Add a line of your own, or write under Notes:.\n"
    "     :wq sends the form, :cq cancels. A question left unmarked means \"your call, tell me what you took\". -->\n"
)


class FormError(ValueError):
    """The form (or the questions) cannot be trusted; `errors` has every problem, one string each."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def one_line(text) -> str:
    return " ".join(str(text).split())


def split_recommended(label: str):
    """('Yes (Recommended)') -> ('Yes', True)."""
    shown = RECOMMENDED_SUFFIX.sub("", one_line(label))
    return shown, shown != one_line(label)


def kind_of(question: dict) -> str:
    return "any" if question.get("multiSelect") else "one"


def check_spec(spec) -> list[dict]:
    """The questions of an AskUserQuestion input (or a bare list of them), or FormError."""
    questions = spec.get("questions") if isinstance(spec, dict) else spec
    errors = []
    if not isinstance(questions, list) or not questions:
        raise FormError(["the input needs a non-empty list of questions"])
    for n, question in enumerate(questions, 1):
        if not isinstance(question, dict) or not one_line(question.get("question") or ""):
            errors.append(f"question {n}: needs a `question` text")
            continue
        options = question.get("options", [])
        if not isinstance(options, list):
            errors.append(f"question {n}: `options` must be a list")
            continue
        for k, option in enumerate(options, 1):
            if not isinstance(option, dict) or not one_line(option.get("label") or ""):
                errors.append(f"question {n}, option {k}: needs a `label`")
    if errors:
        raise FormError(errors)
    return questions


def render(spec) -> str:
    """The form for `spec`: the questions of an AskUserQuestion input (a bare list works), plus an optional `context`."""
    questions = check_spec(spec)
    out = [HELP]
    context = spec.get("context") if isinstance(spec, dict) else None
    if context:
        out.append("## Context\n")
        # a `#` line in the context would start a section of its own
        out.append("\n".join("\\" + line if ANY_HEADING.match(line) else line for line in str(context).strip().split("\n")))
        out.append("")
    for n, question in enumerate(questions, 1):
        kind = kind_of(question)
        open_, close = KIND_BRACKETS[kind]
        out.append(f"## {n}. {one_line(question['question'])} ({kind})\n")
        for option in question.get("options", []):
            shown, suffixed = split_recommended(option["label"])
            star = f"{RECOMMENDED} " if suffixed or option.get("recommended") else ""
            description = one_line(option.get("description") or "")
            out.append(f"- {open_} {close} {star}{shown}{DASH + description if description else ''}")
        out.append("\nNotes:\n")
    return "\n".join(out).rstrip("\n") + "\n"


def with_banner(text: str, errors) -> str:
    """`text` with a comment on top that lists `errors` (their line numbers are those of the file after the banner)."""
    text = BANNER.sub("", text, count=1)
    shift = len(errors) + 2
    lines = ["<!-- tn ask: this form has problems. Fix them and :wq again, or :cq to cancel."]
    for error in errors:
        lines.append("  - " + re.sub(r"^line (\d+)", lambda m: f"line {int(m.group(1)) + shift}", error))
    lines.append("-->")
    return "\n".join(lines) + "\n" + text


class _Section:
    def __init__(self, number: int, line: int, text: str, declared):
        self.number, self.line, self.text, self.declared = number, line, text, declared
        self.options: list[dict] = []
        self.notes: list[str] = []
        self.in_notes = False


def _strip_comments(text: str) -> str:
    """Comments go; their newlines stay, so a line number is still the file's."""
    return COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def _sections(text: str, errors: list) -> list[_Section]:
    sections: list[_Section] = []
    current = None
    for no, line in enumerate(_strip_comments(text).split("\n"), 1):
        if ANY_HEADING.match(line):
            current = None
            found = QUESTION_HEADING.match(line)
            if found:
                body = found.group(2)
                suffix = KIND_SUFFIX.search(body)
                current = _Section(int(found.group(1)), no, KIND_SUFFIX.sub("", body) if suffix else body,
                                   suffix.group(1) if suffix else None)
                sections.append(current)
            continue
        if current is None:
            continue
        notes = None if current.in_notes else NOTES.match(line)
        if notes:
            current.in_notes = True
            current.notes.append(notes.group(1))
        elif current.in_notes:
            current.notes.append(line)
        else:
            option = OPTION.match(line)
            if option:
                _read_option(current, no, option, errors)
    return sections


def _read_option(section: _Section, no: int, found, errors: list) -> None:
    open_, inner, close, rest = found.groups()
    if close != KIND_BRACKETS[BRACKET_KIND[open_]][1]:
        errors.append(f"line {no}: `{open_}{inner}{close}` mixes brackets; use `( )` or `[ ]`")
        return
    mark = inner.strip()
    if mark not in ("", "x", "X"):
        errors.append(f"line {no}: the mark is `{mark}`; use `x` (or leave it empty)")
        return
    text = one_line(rest)
    star = text.startswith(RECOMMENDED)
    if star:
        text = text[len(RECOMMENDED):].strip()
    if not text:
        errors.append(f"line {no}: an option with no text")
        return
    section.options.append({"line": no, "kind": BRACKET_KIND[open_], "marked": bool(mark), "text": text,
                            "recommended": star})


def _match(text: str, known: list):
    """The index of the sender's option that `text` starts with (the longest label wins), or None."""
    best = None
    for index, shown in known:
        if (text == shown or text.startswith(shown + DASH)) and (best is None or len(shown) > len(known[best][1])):
            best = index
    return best


def parse(text: str, spec=None) -> dict:
    """The answers in a form: {"questions": [{number, question, header, kind, selected, ranking, added, notes, unmarked}]}.

    With `spec` (the questions the form was made from) each option line is matched to its original label, a line that
    matches none is listed in `added` (the user's own), and the sections must be those of the spec. Without it the
    label of a line is its text before the first ` — `. `selected` is what is marked, in the order of the file;
    `ranking` is every option in the order of the file.
    """
    questions = check_spec(spec) if spec is not None else None
    errors: list[str] = []
    sections = _sections(text, errors)

    seen: set[int] = set()
    for section in sections:
        if section.number in seen:
            errors.append(f"line {section.line}: question {section.number} appears twice")
        seen.add(section.number)
        if questions is not None and not 1 <= section.number <= len(questions):
            errors.append(f"line {section.line}: question {section.number} was not asked ({len(questions)} questions)")

    answers = []
    for section in sections:
        asked = questions[section.number - 1] if questions is not None and 1 <= section.number <= len(questions) else None
        kind = _kind(section, asked, errors)
        if kind == "one":
            marked = [option for option in section.options if option["marked"]]
            if len(marked) > 1:
                where = ", ".join(str(option["line"]) for option in marked)
                errors.append(f"line {marked[1]['line']}: question {section.number} takes one `( )` but lines {where} "
                              "are marked")
        answers.append(_answer(section, asked, kind))
    if errors:
        raise FormError(errors)

    if questions is not None:
        answered = {answer["number"] for answer in answers}
        for number, asked in enumerate(questions, 1):
            if number not in answered:
                labels = [option["label"] for option in asked.get("options", [])]
                answers.append({"number": number, "question": one_line(asked["question"]), "header": asked.get("header"),
                                "kind": kind_of(asked), "selected": [], "ranking": labels, "added": [], "notes": "",
                                "unmarked": True, "missing": True})
        answers.sort(key=lambda answer: answer["number"])
    return {"questions": answers}


def _kind(section: _Section, asked, errors: list) -> str:
    """`one` or `any` for a section: what its options are, else what the heading or the sender said; a clash is an error."""
    marker = {option["kind"] for option in section.options}
    if len(marker) > 1:
        errors.append(f"line {section.line}: question {section.number} mixes `( )` and `[ ]` options")
        return "one"
    said = {"its heading says": section.declared, "it was asked as": kind_of(asked) if asked else None}
    if marker:
        kind = marker.pop()
        for who, want in said.items():
            if want and want != kind:
                errors.append(f"line {section.line}: question {section.number} has {BOX[kind]} options but "
                              f"{who} ({want})")
        return kind
    return said["its heading says"] or said["it was asked as"] or "one"


def _answer(section: _Section, asked, kind: str) -> dict:
    known = []
    if asked:
        for index, option in enumerate(asked.get("options", [])):
            known.append((index, split_recommended(option["label"])[0]))
    selected, ranking, added = [], [], []
    for option in section.options:
        index = _match(option["text"], known)
        if index is not None:
            label = asked["options"][index]["label"]
        else:
            label = option["text"].split(DASH, 1)[0].strip()
            added.append(label)
        if label not in ranking:
            ranking.append(label)
        if option["marked"] and label not in selected:
            selected.append(label)
    notes = "\n".join(section.notes).strip()
    return {"number": section.number, "question": one_line(asked["question"]) if asked else section.text,
            "header": asked.get("header") if asked else None, "kind": kind,
            "selected": selected, "ranking": ranking, "added": added, "notes": notes, "unmarked": not selected}
