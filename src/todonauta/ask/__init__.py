"""`tn ask`: put a decision in front of the user as an editable markdown form (ADR-013, ADR-040)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DESCRIPTION = """\
Show questions as a markdown form in a split next to this session, wait for the
user to fill it in, and print their answers as JSON.

QUESTIONS is a JSON file, or - for stdin, shaped like the input of Claude
Code's AskUserQuestion tool, plus an optional "context" (markdown shown above
the questions):

  {"questions": [{"question", "header", "multiSelect",
                  "options": [{"label", "description"}]}]}

In the form, ( ) is pick one and [ ] pick any, the order of the lines is the
order of preference, and Notes: is free text. :wq sends it, :cq cancels.

A question whose options are all image files (the labels are paths; at least two
options, one answer) is not put in the form: the `sorter` of config.toml is run
with --format image and shows the pictures two at a time in a pane of its own.
Their order, best first, is the answer: `ranking`, with its top as `selected`
and `compared` true. Other questions of the same call still go to the form.
With no `sorter`, the pictures stay in the form as text.

Exit status:
  0  sent
  1  cancelled (the pictures too: no result)
  2  the form or the pictures' sorter failed, or the input is wrong
  3  the form was still invalid after it was sent back twice

Environment:
  TN_ASK_SPLIT       a command that runs its last argument in a second pane
                     and returns when the pane closes; without it, the form
                     opens in this terminal, when there is one
  TN_ASK_EDITOR      the editor (default: nvim)
  TN_ASK_KEYS        extra nvim keys that toggle a mark, separated by spaces,
                     e.g. ",mtx" (Enter always does)
  TN_ASK_AWAY_AFTER  seconds idle after which the user counts as away and no
                     split is opened (exit 2; default: 300, inf for never)
  TN_ASK=off         set in Claude Code's environment: the hook lets the dialog
                     through
  TN_ASK_DIR         where the forms are kept, for a week
                     (default: $XDG_STATE_HOME/todonauta/ask)

To switch it on in Claude Code, run `tn ask --setup` once, in iTerm2 or tmux.
It registers the hook and writes TN_ASK_SPLIT into Claude Code's settings.json
(backed up first): the built-in opener, unless --split names your own, and
TN_ASK_KEYS with --keys. --dry-run shows the change first, and
`tn ask --teardown` takes it all out. New sessions pick it up."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tn ask", description=DESCRIPTION,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("questions", nargs="?", metavar="QUESTIONS", help="the questions as JSON: a file, or - for stdin")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--render", action="store_true", help="print the form and stop; open nothing")
    modes.add_argument("--parse", metavar="FORM", help="read a form that is already filled (QUESTIONS is optional) and print its answers")
    modes.add_argument("--hook", action="store_true",
                       help="run as Claude Code's PreToolUse hook for AskUserQuestion (JSON on stdin): it denies the dialog and tells Claude to run tn ask on its questions")
    modes.add_argument("--setup", action="store_true",
                       help="switch the form on in Claude Code: register the hook and write TN_ASK_SPLIT into its settings.json")
    modes.add_argument("--teardown", action="store_true",
                       help="switch it off: take the hook, TN_ASK_SPLIT and TN_ASK_KEYS out of Claude Code's settings.json")
    modes.add_argument("--open", metavar="KIND", choices=("auto", "tmux", "iterm2"),
                       help="the built-in opener (auto, tmux or iterm2): run the shell line given in place of QUESTIONS in a "
                            "split of this terminal and return when the split is gone; what --setup writes when there is no --split")
    setup = parser.add_argument_group("with --setup or --teardown")
    setup.add_argument("--split", metavar="CMD",
                       help="the opener for TN_ASK_SPLIT: a command that runs its last argument in a new pane and returns when it closes")
    setup.add_argument("--keys", metavar="KEYS", help='TN_ASK_KEYS: extra nvim keys that toggle a mark, e.g. ",mtx" ("" takes them out)')
    setup.add_argument("--dry-run", action="store_true", help="show the change to settings.json and write nothing")
    return parser


def load_spec(source: str):
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text()
        return json.loads(text)
    except (OSError, ValueError) as bad:
        raise SystemExit(f"tn ask: cannot read the questions from {source}: {bad}")


def main(argv=None, env=os.environ) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.hook:
        from todonauta.ask import hook
        return hook.main()
    if args.setup or args.teardown:
        if args.questions:
            parser.error("--setup and --teardown take no QUESTIONS")
        if args.teardown and (args.split or args.keys is not None):
            parser.error("--split and --keys go with --setup")
        from todonauta.ask import setup
        return setup.run(args.teardown, args.dry_run, env, args.split, args.keys)
    if args.split or args.keys is not None or args.dry_run:
        parser.error("--split, --keys and --dry-run go with --setup or --teardown")
    if args.open:
        if not args.questions:
            parser.error("--open needs the shell line to run")
        from todonauta.ask import openers
        return openers.open_split(args.open, args.questions, env)

    from todonauta.ask import form, session
    if args.parse:
        spec = load_spec(args.questions) if args.questions else None
        result = session.parse_file(Path(args.parse), spec)
    else:
        if not args.questions:
            build_parser().error("QUESTIONS is needed (a JSON file, or - for stdin)")
        spec = load_spec(args.questions)
        if args.render:
            print(form.render(spec), end="")
            return 0
        if env.get("TN_ASK_SPLIT"):
            # a split for no one: a headless session has the opener from the settings too, and the user's own
            # opener may split the window in front (ADR-052)
            from todonauta.ask import hook
            seconds = hook.idle_seconds()
            if seconds is not None and seconds >= hook.away_after(env):
                print(f"tn ask: the user is away (idle {seconds:.0f} s, TN_ASK_AWAY_AFTER {hook.away_after(env):g}): "
                      "the form was not opened; ask in your reply instead", file=sys.stderr)
                return 2
        directory = session.state_dir(env)
        source = Path(args.questions)
        stem = source.with_suffix("") if source.parent == directory else session.new_stem(directory)
        session.prune(directory)
        from todonauta.ask import tab_status
        try:
            with tab_status.waiting_on_user(env):  # the tab reads idle while the form waits on the user
                result = session.ask(spec, stem.with_suffix(".md"), env,
                                     log=lambda text: print(text, file=sys.stderr, flush=True))
        except (form.FormError, session.AskError) as bad:
            print(f"tn ask: {bad}", file=sys.stderr)
            return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return session.EXIT[result["status"]]
