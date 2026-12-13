"""Tab completion for `tn` in zsh: `_TN_COMPLETE=zsh_complete tn` prints what the Tab key offers, in click's protocol.

The zsh function `_tn` (`tn.zsh`) sets COMP_WORDS and COMP_CWORD and runs `tn` that way; `cli.main` hands the run here before
anything else. A word of the picker (`ls`, `new`, `open`, `-w`) is answered by click itself, as it answered for `proj`: project
names, `-w` and `--sort` values. The first word and the verbs of `tn todo` come from the argparse parsers, so a new command or
verb is offered with no edit here. Click loads only for the picker's words.
"""

import argparse
import os
import shlex

from todonauta import cli


def subcommands(parser):
    """(name, help) of a parser's subcommands, in the order it lists them; an alias is not offered.

    argparse keeps no public list of them: `_choices_actions` is what its own `--help` reads, and a test holds this to it.
    """
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return [(choice.dest, choice.help or "") for choice in action._choices_actions]
    return []


def words():
    """(the words after `tn` that are complete, the word the cursor is in), from the variables the zsh function sets."""
    raw = os.environ.get("COMP_WORDS", "")
    try:
        found = shlex.split(raw)
    except ValueError:  # an open quote: the same words, split plainly
        found = raw.split()
    cword = int(os.environ.get("COMP_CWORD") or 0)
    return found[1:cword], found[cword] if cword < len(found) else ""


def offer(choices, incomplete):
    """Print the choices that start with what is typed: `plain`, the value, the one-line help (or `_`), a line each.

    zsh adds them with `_describe -U`, which does no matching of its own, so the filter is here.
    """
    for name, help_text in choices:
        if name.startswith(incomplete):
            print("plain", name, " ".join(help_text.split()) or "_", sep="\n")


def picker_complete():
    """Click's answer for the picker's words: its group runs as `tn` and reads the same two variables."""
    from todonauta import picker

    return picker.main([])


def main():
    args, incomplete = words()
    if not args:
        if incomplete.startswith("-"):
            return picker_complete()  # -w, --where
        offer(subcommands(cli.build_parser()), incomplete)
    elif args[0].startswith("-") or args[0] in cli.PICKER_COMMANDS:
        return picker_complete()
    elif args[0] == "todo" and len(args) == 1:
        from todonauta import todo  # 3000 lines: loaded for this branch only

        offer(subcommands(todo.build_parser()), incomplete)
    return 0
