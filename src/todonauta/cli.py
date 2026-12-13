"""The `tn` command; `todonauta` and `python -m todonauta` are the same command.

Stdlib only at import time: `tn todo hook` runs on every hook event, so what the picker needs is imported by the code
that runs the picker, never here, and the list's code (`todonauta.todo`) loads only when `tn todo` runs.
"""

import argparse
import os
import shutil
import sys

from todonauta import __doc__ as DESCRIPTION

SHELLS = ("zsh",)
# The picker's commands (`todonauta.picker`, a click group): `main` hands them, and a leading -w, to it before argparse reads
# anything. The last two are fzf's hidden callbacks.
PICKER_COMMANDS = ("ls", "list", "new", "open", "picker-list", "preview")


def build_parser():
    # The name is fixed: argparse would otherwise print whichever name ran, or `__main__.py` for `python -m todonauta`.
    parser = argparse.ArgumentParser(prog="tn", description=DESCRIPTION)
    # Declared for the help only: `main` hands -w and the project commands to the picker before this parser sees them.
    parser.add_argument("-w", "--where", metavar="WHERE", help="where the picker opens a project: same (default), split or window")
    parser.epilog = (
        "Bare, tn opens the picker. `tn COMMAND --help` shows a command's own help. The paths it uses (projects_dir, "
        "personal_list, rules_file) are set in ~/.config/todonauta/config.toml ($XDG_CONFIG_HOME/todonauta when that is set)."
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", title="commands")
    commands.add_parser("ls", aliases=["list"], add_help=False, help="table of the projects; `tn ls --help` lists its sort keys")
    commands.add_parser("new", add_help=False, help="scaffold a project folder: a starter CLAUDE.md and git init")
    commands.add_parser("open", add_help=False, help="open a project's TODO.md in $EDITOR, the shell in the project")
    # `todo` is declared so the help lists it; `main` hands it its arguments before this parser sees them.
    commands.add_parser("todo", add_help=False, help="the project's TODO.md task list; bare, it prints the head")
    commands.add_parser("ask", add_help=False, help="show questions as a markdown form to fill in, and print the answers")
    commands.add_parser("fausti", add_help=False, help="print or set this iTerm2 window's FaustiMode: off, manual or auto")
    commands.add_parser("close", add_help=False, help="close this Claude Code session a few seconds after its turn ends (the last step of /done)")
    commands.add_parser("tab", add_help=False, help="set this iTerm2 tab's status, idle or working (the shell function runs it)")
    commands.add_parser("stats", add_help=False, help="report how long your Claude Code sessions run, from its transcripts")
    commands.add_parser("review-gate", add_help=False, help="the plugin's hook that denies `tn todo done --reviewed` when no reviewer ran")
    shell_help = "print the shell function that lets tn cd into the project it opens: put `eval \"$(tn shell zsh)\"` in ~/.zshrc"
    shell = commands.add_parser("shell", help=shell_help, description=shell_help)
    shell.add_argument("shell", choices=SHELLS, help="the shell (zsh only, for now)")
    return parser


def shell_function(shell):
    """The text of the function that `tn` needs in the user's shell (a child process cannot cd its parent)."""
    from importlib.resources import files  # here, not at the top: it costs ~30 ms and `tn todo hook` runs on every hook event

    return files("todonauta").joinpath(f"tn.{shell}").read_text(encoding="utf-8")


def picker_can_run():
    """The picker is fzf on a terminal: with stdin a pipe or a file, or no fzf, it would wait on nothing or fail late."""
    return sys.stdin is not None and sys.stdin.isatty() and shutil.which("fzf") is not None


def names_no_command(argv):
    """True when argv is only the -w option (`tn -w split`, `-ws`, `--where=window`): the picker runs, so the guard applies."""
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg in ("-w", "--where"):
            del rest[:1]  # its value
        elif not arg.startswith(("-w", "--where=")):
            return False
    return True


def run_picker(argv):
    """The picker's click group (`todonauta.picker`), imported only here: nothing else in the command loads click."""
    from todonauta import picker

    return picker.main(argv)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if os.environ.get("_TN_COMPLETE") == "zsh_complete":
        # First of all: zsh runs tn with no arguments, and bare tn would open the picker on the terminal it shares (tn.zsh's `_tn`).
        from todonauta import completion

        return completion.main()
    if argv[:1] == ["todo"]:
        # Before argparse: it must not read the verb's own arguments (`--help`, `add -- text`). Only the list's code is loaded.
        from todonauta import todo

        return todo.main(argv[1:] or ["head"])
    if argv[:1] == ["ask"]:
        from todonauta import ask

        return ask.main(argv[1:])
    if argv[:1] == ["fausti"]:
        from todonauta import fausti

        return fausti.main(argv[1:])
    if argv[:1] == ["close"]:
        from todonauta import close

        return close.main(argv[1:])
    if argv[:1] == ["tab"]:
        from todonauta import tab

        return tab.main(argv[1:])
    if argv[:1] == ["stats"]:
        from todonauta import stats

        return stats.main(argv[1:])
    if argv[:1] == ["review-gate"]:
        from todonauta import review_gate  # stdlib only: the plugin runs it on every Bash call

        return review_gate.main(argv[1:])
    if argv and (argv[0] in PICKER_COMMANDS or argv[0].startswith(("-w", "--where"))):
        if names_no_command(argv) and not picker_can_run():
            build_parser().print_help(sys.stderr)
            return 2
        return run_picker(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "shell":
        sys.stdout.write(shell_function(args.shell))
        return 0
    if not picker_can_run():
        parser.print_help(sys.stderr)
        return 2
    return run_picker([])
