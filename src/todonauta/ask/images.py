"""A `tn ask` question whose options are pictures: the sorter shows them two at a time, not the form (ADR-040's amendment of 2026-12-11). Stdlib only.

A question is a picture question when it takes one answer (`multiSelect` false), has at least two options and every
option label is the path of an image file that exists (`~` and a `(Recommended)` suffix are read, the suffix is not part
of the path). The `sorter` setting of config.toml (ADR-063) runs it: `<sorter> --format image -o OUT IN`, IN holding one
absolute path a line. The sorter draws two pictures at a time in a pane of its own, the user picks, and it writes every
path to OUT, best first. That order is the answer: `ranking`, with its top as `selected`.

Each question is shown through a link in a folder made for that run, never the file's own path: a sorter that remembers
its verdicts per pair of paths would otherwise answer a question it was asked before, or about another matter, from
its memory, with no pane. With no `sorter` set (or a config.toml that cannot be read) a picture question stays in the form,
as text.
"""

from __future__ import annotations

import mimetypes
import os
import subprocess
import tempfile
from pathlib import Path

from todonauta.ask import form as formlib

READ_ME = (
    "A question with `compared: true` had pictures as options: the user compared them two at a time and `ranking` is their "
    "order, best first, `selected` its top; one they finished early is ranked only as far as they compared."
)


class SorterError(Exception):
    """The sorter could not run or gave an answer that cannot be read: the pictures cannot be shown (exit 2)."""


def files_of(question: dict) -> list[Path] | None:
    """The image files a question's options name, in the order of the options, or None when it is not a picture question."""
    options = question.get("options") or []
    if question.get("multiSelect") or len(options) < 2:
        return None
    files = []
    for option in options:
        shown, _ = formlib.split_recommended(option["label"])
        path = Path(os.path.abspath(os.path.expanduser(shown)))
        if not (mimetypes.guess_type(path.name)[0] or "").startswith("image/") or not path.is_file():
            return None
        files.append(path)
    return files if len(set(files)) == len(files) else None


def configured_sorter() -> Path | None:
    """The `sorter` of config.toml, or None when it names none. A config.toml that cannot be read is a ValueError naming it."""
    from todonauta import delegate  # here, not at the top: it reads config.toml when it loads, and a form needs none of that
    return delegate.settings()["sorter"]


def rank(files: list[Path], sorter: Path, run=subprocess.run) -> list[Path] | None:
    """`files` best first, as the user ranked them, or None when they answered nothing (the sorter wrote no result)."""
    with tempfile.TemporaryDirectory(prefix="tn-ask-") as tmp:
        folder = Path(tmp)
        links = {}
        for number, file in enumerate(files):
            (folder / str(number)).mkdir()
            link = folder / str(number) / file.name
            link.symlink_to(file)
            links[str(link)] = file
        src, dst = folder / "pictures.txt", folder / "ranked.txt"
        src.write_text("\n".join(links) + "\n", encoding="utf-8")
        try:
            # files, not a pipe (two uv processes in one pipeline race for the terminal); its stdout is not ours, which
            # is the answer's JSON
            done = run([str(sorter), "--format", "image", "-o", str(dst), str(src)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL)
        except OSError as bad:
            raise SorterError(f"cannot run the sorter {sorter}: {bad}") from None
        if done.returncode:
            raise SorterError(f"the sorter {sorter.name} exited {done.returncode}")
        try:
            lines = [line.strip() for line in dst.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            lines = []
        if not lines:  # a pane closed before any answer writes nothing
            return None
        ranked = [links[line] for line in lines if line in links]
        if len(ranked) != len(lines) or len(set(ranked)) != len(files):
            raise SorterError(f"the sorter {sorter.name} returned {len(lines)} line(s) that are not the {len(files)} pictures")
        return ranked


def answer(number: int, question: dict, files: list[Path], ranked: list[Path]) -> dict:
    """The answer for a picture question, shaped as the form's (`form.parse`): the labels as the sender wrote them."""
    label_of = {file: option["label"] for file, option in zip(files, question["options"])}
    ranking = [label_of[file] for file in ranked]
    return {"number": number, "question": formlib.one_line(question["question"]), "header": question.get("header"),
            "kind": "one", "selected": ranking[:1], "ranking": ranking, "added": [], "notes": "", "unmarked": False,
            "compared": True}
