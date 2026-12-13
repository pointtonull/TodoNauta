"""`tn ask`: write the form, open it next to the session, wait for it, read it back (ADR-013, ADR-040). Stdlib only.

The form is shown by an editor run through an *opener*: `TN_ASK_SPLIT`, a command that takes the shell line to run as its
last argument, runs it in a second pane and returns when that pane is closed (a split helper of the user's terminal; `tn ask
--setup` writes it into Claude Code's settings). With none set, `tn ask` runs the editor in the terminal it was started
from, if it has one. The editor is `TN_ASK_EDITOR`, else nvim (with the package's ftplugin), else `$VISUAL`, `$EDITOR`, `vi`.

The editor is never the opener's own process: it runs as `<editor>; echo $? > <rc file>` under `sh -c`, so the pane always
closes cleanly (an opener keeps a pane whose command failed, and `:cq` is a failure) and the exit status is read from the
side file. A pane closed some other way leaves no status, which is a cancel. The side file is also what ends the wait: once
it holds a status, an opener still running after GRACE seconds is ended (one that lost its terminal, an iTerm2 helper
whose connection dropped, would wait for the pane forever), and the status wins over the opener's own exit code.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from todonauta.ask import form as formlib
from todonauta.ask import images

NVIM_DIR = Path(__file__).resolve().parent.parent / "nvim"  # the ftplugin, put on nvim's runtimepath
FILETYPE = "markdown.todonauta_ask"
MAX_ROUNDS = 3  # a form with problems is sent back this many times in all
KEEP_DAYS = 7
POLL = 0.2  # seconds between looks at the rc file while the opener runs
GRACE = 2.0  # seconds an opener has to return by itself once the rc file holds a status, before it is ended

SENT, CANCELLED, INVALID = "sent", "cancelled", "invalid"
EXIT = {SENT: 0, CANCELLED: 1, INVALID: 3}  # 2 is for a setup problem (AskError) and a usage error

READ_ME = (
    "`selected` is what the user marked, in the order they left it; `ranking` is every option in their order of "
    "preference, top first: when the top one fails, take the next; `added` lists options they wrote themselves; "
    "`notes` is free text. `unmarked` means they left that question to you: choose, say what you took, and take no action on it that cannot be "
    "undone."
)


class AskError(Exception):
    """The form cannot be shown (no opener, no editor, a bad input): exit 2."""


def state_dir(env=os.environ) -> Path:
    if env.get("TN_ASK_DIR"):
        return Path(env["TN_ASK_DIR"])
    return Path(env.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "todonauta" / "ask"


def own_command(argv0: str | None = None, executable: str | None = None) -> str:
    """The shell words that run this very `tn` again, not the `tn` first on PATH (another program can have the name).

    That is the running script's absolute path, a link left a link (`~/.local/bin/tn` still works after a reinstall), or
    `<this python> -m todonauta` when it was not started as a script (`python -m todonauta`)."""
    argv0 = sys.argv[0] if argv0 is None else argv0
    path = os.path.abspath(argv0) if argv0 else ""
    if path and not path.endswith(".py") and os.path.isfile(path) and os.access(path, os.X_OK):
        return shlex.quote(path)
    return f"{shlex.quote(executable or sys.executable)} -m todonauta"


def prune(directory: Path, days: int = KEEP_DAYS) -> None:
    cutoff = time.time() - days * 86400
    for path in directory.glob("*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def new_stem(directory: Path) -> Path:
    """A free path without extension in `directory`: the questions are `<stem>.json`, the form `<stem>.md`."""
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    stem = directory / base
    n = 1
    while any(stem.with_suffix(suffix).exists() for suffix in (".json", ".md", ".rc")):
        n += 1
        stem = directory / f"{base}-{n}"
    return stem


def editor_argv(form_path: Path, first_option: int, env=os.environ) -> list[str]:
    if env.get("TN_ASK_EDITOR"):
        return [*shlex.split(env["TN_ASK_EDITOR"]), str(form_path)]
    nvim = shutil.which("nvim", path=env.get("PATH"))
    if nvim:
        # `-c`, not `--cmd`: a plugin manager that rebuilds 'runtimepath' at startup would drop what `--cmd` added
        return [nvim, "-c", f"lua vim.opt.rtp:append({json.dumps(str(NVIM_DIR), ensure_ascii=False)})",
                "-c", f"set filetype={FILETYPE}", f"+{first_option}", str(form_path)]
    return [*shlex.split(env.get("VISUAL") or env.get("EDITOR") or "vi"), str(form_path)]


def pane_command(argv: list[str], rc_path: Path) -> str:
    """The line the opener runs: the editor, then its exit status in `rc_path`. One `sh -c`, so any shell can type it."""
    return shlex.join(["sh", "-c", f"{shlex.join(argv)}; echo $? > {shlex.quote(str(rc_path))}"])


def read_status(rc_path: Path) -> int | None:
    """The editor's exit status from the rc file; None while there is none (`echo $? >` empties the file before it writes)."""
    try:
        return int(rc_path.read_text())
    except (OSError, ValueError):
        return None


def end(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=GRACE)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run_opener(opener: str, line: str, rc_path: Path) -> int | None:
    """Run the opener until its pane is closed, or until the rc file holds a status (then it has GRACE seconds to return)."""
    proc = subprocess.Popen([*shlex.split(opener), line])
    try:
        while (status := read_status(rc_path)) is None:
            try:
                code = proc.wait(timeout=POLL)
            except subprocess.TimeoutExpired:
                continue
            status = read_status(rc_path)
            if status is None and code != 0:
                raise AskError(f"TN_ASK_SPLIT ({opener}) failed with exit {code}")
            return status
        try:
            proc.wait(timeout=GRACE)
        except subprocess.TimeoutExpired:
            pass
        return status
    finally:
        end(proc)  # also on an exception (Ctrl-C), as subprocess.run does


def show(argv: list[str], rc_path: Path, env=os.environ, run=subprocess.run) -> int | None:
    """Open the editor and wait for it; its exit status, or None when the pane closed without one."""
    rc_path.unlink(missing_ok=True)
    opener = env.get("TN_ASK_SPLIT")
    if opener:
        return run_opener(opener, pane_command(argv, rc_path), rc_path)
    if sys.stdin.isatty() and sys.stdout.isatty():
        return run(argv).returncode
    raise AskError(
        "no way to show the form: run `tn ask --setup`, or set TN_ASK_SPLIT to a command that runs its last argument "
        "in a second pane and returns when the pane closes, or run `tn ask` in a terminal"
    )


def first_option_line(text: str) -> int:
    for n, line in enumerate(text.split("\n"), 1):
        if line.startswith(("- ( )", "- [ ]")):
            return n
    return 1


def read_back(form_path: Path, spec) -> tuple[dict, list[str]]:
    """What the form says now: (the answers, []) or ({}, the problems)."""
    try:
        return formlib.parse(form_path.read_text(), spec), []
    except formlib.FormError as bad:
        return {}, bad.errors


def ask_form(spec, form_path: Path, env, run, say) -> dict:
    """Show the form for `spec` (written to `form_path`) until it is sent, cancelled or still wrong after MAX_ROUNDS."""
    formlib.check_spec(spec)
    rc_path = form_path.with_suffix(".rc")
    written = formlib.render(spec)
    form_path.write_text(written)
    for round_ in range(1, MAX_ROUNDS + 1):
        say(f"tn ask: the form is open: {form_path}")
        status = show(editor_argv(form_path, first_option_line(written), env), rc_path, env, run)
        if status != 0:
            return {"status": CANCELLED, "form": str(form_path)}
        answers, problems = read_back(form_path, spec)
        if not problems:
            return {"status": SENT, "unchanged": form_path.read_text() == written, "form": str(form_path), **answers,
                    "read_me": READ_ME}
        if round_ == MAX_ROUNDS:
            return {"status": INVALID, "errors": problems, "form": str(form_path)}
        say(f"tn ask: the form has {len(problems)} problem(s); it is sent back")
        written = formlib.with_banner(form_path.read_text(), problems)
        form_path.write_text(written)
    raise AssertionError("unreachable")


def ask(spec, form_path: Path, env=os.environ, run=subprocess.run, log=None) -> dict:
    """The answers to `spec`. A question whose options are pictures is ranked by the sorter of config.toml, one pane a
    question (ADR-040's amendment of 2026-12-11); the others go to the form, written to `form_path`, as one form."""
    say = log or (lambda _: None)
    questions = formlib.check_spec(spec)
    pictures = {index: files for index, question in enumerate(questions) if (files := images.files_of(question))}
    sorter = None
    if pictures:
        try:
            sorter = images.configured_sorter()
        except ValueError as bad:
            say(f"tn ask: the pictures stay in the form, as text: {bad}")
        else:
            if sorter is None:
                say("tn ask: the pictures stay in the form, as text: config.toml sets no `sorter`")
    if sorter is None:
        return ask_form(spec, form_path, env, run, say)

    compared = []
    for index, files in pictures.items():
        say(f"tn ask: question {index + 1} has pictures: {sorter.name} shows them two at a time")
        try:
            ranked = images.rank(files, sorter, run)
        except images.SorterError as bad:
            raise AskError(str(bad)) from None
        if ranked is None:
            return {"status": CANCELLED}
        compared.append(images.answer(index + 1, questions[index], files, ranked))
    others = [number for number in range(1, len(questions) + 1) if number - 1 not in pictures]
    if not others:
        return {"status": SENT, "questions": compared, "read_me": f"{READ_ME} {images.READ_ME}"}
    rest = {"questions": [questions[number - 1] for number in others]}
    if isinstance(spec, dict) and spec.get("context"):
        rest["context"] = spec["context"]
    result = ask_form(rest, form_path, env, run, say)
    if result["status"] == SENT:  # the form numbered its questions again from 1
        for answer in result["questions"]:
            answer["number"] = others[answer["number"] - 1]
        result["questions"] = sorted([*compared, *result["questions"]], key=lambda answer: answer["number"])
        result["read_me"] = f"{result['read_me']} {images.READ_ME}"
    return result


def parse_file(form_path: Path, spec=None) -> dict:
    """`tn ask --parse`: a form that is already filled (one whose `tn ask` was cut short)."""
    answers, problems = read_back(form_path, spec)
    if problems:
        return {"status": INVALID, "errors": problems, "form": str(form_path)}
    return {"status": SENT, "form": str(form_path), **answers, "read_me": READ_ME}
