"""`tn review-gate`, the plugin's PreToolUse hook (matcher "Bash|Monitor"): `tn todo done --reviewed` needs a reviewer that really ran in this session (TodoNauta ADR-029).

Carried from the author's own hook script (ADR-068); `s.todo` below is the author's alias of `tn todo`, and it is read the same.

ADR-027 made `tn todo done` refuse, in a Claude session, until the session passes `--reviewed '<verdict>'`. That flag certifies itself: a
session can pass it with no review behind it. This hook reads the session transcript and denies the call unless a fresh reviewer
(a subagent started from the brief `tn todo done` prints) answered `VERDICT: HOLDS` for that very task.

What the transcript has to show, all of it read from fields the harness sets, never from text a session can write:

  - an `Agent` tool call (assistant row) that is not a fork, whose prompt has a `Task: <text>` line and the brief's sentence
    "Your job is to show it is not" (BRIEF_MARKER; a test pins it to `s.todo`'s brief);
  - its report: the tool result of that call (a foreground agent), or a user row with `origin.kind == "peer"` and `origin.from` an agent
    id this transcript launched (a background agent), or, when the report landed while the session was mid-turn, an `attachment` row of
    type `queued_command` whose own `origin` is such a peer (seen in a real transcript). A peer row from any other id, a `queue-operation`
    row (it has no origin), or the same words printed by a Bash `echo`, count for nothing;
  - the latest verdict says HOLDS: of every report of every reviewer of that task, the one furthest down the transcript that has a line
    starting with `VERDICT:` (its last such line). A later BROKEN, from the same reviewer after a follow-up or from a second one, undoes an
    earlier HOLDS. The `--reviewed` value is that line or a prefix of it (a prefix lets the session cut a tail with a `$` or a backtick in
    it, which a shell would expand);
  - the `done` selector is the whole text of the reviewer's `Task:` line (whitespace and case aside), so a verdict for one task cannot close
    another: a piece of the text is not enough, because `s.todo` could resolve a piece to a different task. A number or no selector is
    denied: name the task by its text, as the brief's re-run line does.

Also denied: an `s.todo done` command that sets or unsets PTODO_REVIEW or CLAUDECODE (`PTODO_REVIEW=off s.todo done x`, `export`, `unset`,
`env -u CLAUDECODE ...`, `env -i ...`). Those switches are the user's, and changing one in the same command would skip the gate this hook
backs. A task text or a pattern that only names the variable is not a change. Bash state does not persist between calls, so a per-command
check is enough. A plain `s.todo done` with none of this is left to `s.todo`, which gates it itself.

The command comes from `Bash` and `Monitor` (`tool_input.command`) and from the tools that `review_tools` of config.toml names (ADR-068's
amendment of 2026-12-10: the package names none; `tool_input.command` or `tool_input.cmd`, a string or an argv list, joined with shlex.join);
any other tool is let through. A hook entry the user adds to Claude Code's settings for such a tool, with its name as the matcher, is what
sends the call here: the plugin's own matcher is "Bash|Monitor". It is read with shlex, split on `;`, `&&`, `||`, `|`, `&`, `(`, `)`, `<(`, `>(` and newlines, after a
backslash-newline is removed; redirections (`2>&1`, `>f`, `&>f`) are dropped. It counts as `done` when a token whose basename is `s.todo`
(or `tn todo`, `todonauta todo`) is followed by `done`, behind any wrapper (`env`, `sudo`, `nohup`, `VAR=x`), and also inside
`bash|sh|zsh|dash -c '...'`, `eval`, `$(...)`, backticks (even as an argument of `echo`: the shell runs them first), a here-string
(`bash <<< '...'`) and a pipe into a shell (`echo '...' | bash`), nested two levels deep. `--rev`, `--revi` and `--reviewed=V` are the same
option (argparse abbreviations). `grep 'done --reviewed' /usr/local/bin/s.todo` or `s.todo add 'x: s.todo done'` (a printer, and the arguments of
`s.todo` itself) are not `done` and pass untouched. This stops casual self-certification; it is not a sandbox.

Deny what it sees and cannot read (the fourth round of review: enumerating the wrappers that can carry the text never ends): any other word
that holds the text `s.todo done` (or `tn todo done`) is denied as unreadable, whatever the program is: `ssh host 's.todo done x'`,
`tmux send-keys '...'`, `python3 -c '...'`, `sed '/s.todo done/p'`, `git commit -m '...'`, a script nested deeper than two shells. A
pane or a host that does not carry CLAUDECODE would close the task with no brief, so even a plain `done` counts. The way out is a plain
command (no wrapper), and `git commit -F <file>` for a message that names the command.

The fifth round of review added three more rules of the same kind. (1) Program names are read the way macOS runs them, without regard to
case (`S.TODO`, `/opt/bin/S.Todo`, `TN todo done`, `BASH -c`): its file system ignores case. (2) A `done` whose arguments a shell expands
(`$F`, `"$@"`, `$(...)`, backticks, `{a,b}`, `{1..3}`) is denied as unreadable, and so is one behind `xargs` (not a wrapper): the words
`s.todo` gets are not the words the hook read, and a `--reviewed` can be among them. A single-quoted `$` or backtick is text and stays fine.
(3) Reading a command has a time budget (BUDGET, 8 s; the hook's own timeout is 20 s, and a hook that times out lets the command run):
when it runs out, a command that names `todo` and `done` is denied and any other is let through. Runs of `eval` or of shell words are read
once, not once per word.

Not covered, and said in ADR-029: a call hidden from the parser (a script file, a variable that holds the command or part of its name, a
copy of `s.todo` under another name, `base64` or `curl` into a shell, a glob in the arguments), a plain `done` (the hook guards only
`--reviewed`: a list with `review: adversarial` is what stops a plain one), a tool that runs a shell and is not in the matcher, a reviewer prompt the
session wrote softly, a `SendMessage` that coaxes a reviewer into HOLDS, an Edit of TODO.md straight to `[x]` or of the hook, the settings
or the list's `review:` key, a `claude --resume` that starts a new transcript file, and a verdict that is stale because the work changed
after the review.

Lets the call through (no output) when:
  - the tool is not Bash, Monitor or one that `review_tools` names, or the command has no `s.todo done`,
  - REVIEW_GATE=off in the environment of Claude Code itself (for the user; a session cannot set it for a hook, as a hook does not read the
    environment of the command it checks),
  - anything goes wrong in the hook: it never breaks a tool call (traceback to LOG_PATH).
It denies, with the whole procedure in the reason, when the transcript is missing or unreadable or holds no matching reviewer: the trigger is
narrow (`s.todo done --reviewed` or a bypass), so this costs nothing elsewhere. Every denial is logged to LOG_PATH.

Registered by the plugin (`claude/hooks/hooks.json`, ADR-059) under PreToolUse, in a group of its own with the matcher "Bash|Monitor" (a hook
that checks only `Bash` is skipped by Monitor) and a 20 s timeout, above BUDGET.

  tn review-gate                                 hook mode: PreToolUse JSON on stdin
  tn review-gate --check 'CMD' --transcript FILE print `allow` or `deny: <reason>` for a command and a transcript (exit 1 on deny)

Env: REVIEW_GATE=off disables it. The module is stdlib only and runs on every Bash call, so keep its imports short.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import shlex
import sys
import time
import traceback
from dataclasses import dataclass, field

BRIEF_MARKER = "Your job is to show it is not"  # a sentence of `s.todo`'s review brief; test_h_review_gate pins it
LOG_PATH = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "todonauta", "review_gate.log")  # beside `tn close`'s log
AGENT_TOOLS = ("Agent", "Task")  # the subagent tool's name, now and before
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "ash", "yash", "csh", "tcsh", "fish", "xonsh", "pwsh", "su"}  # `su root -c '...'` runs its script in a shell
SINGLE_QUOTED = str.maketrans({"`": "", "$": ""})  # what neutralize() puts in place of `$` and a backtick inside single quotes
RESTORE = str.maketrans({"": "`", "": "$"})
UNQUOTE = str.maketrans("", "", "\"'\\")  # quotes and backslashes a shell removes from a word before it runs it
PRINTERS = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "cat", "head", "tail", "less", "man", "which", "type", "wc", "diff", "ls", "printenv"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAPPERS = {"env", "sudo", "doas", "nohup", "timeout", "time", "command", "builtin", "exec", "nice", "ionice", "stdbuf", "setsid", "caffeinate", "do", "then", "else", "elif", "if", "while", "until", "!", "{", "}"}  # run the next command with this environment
NUMBER = re.compile(r"\d+(?:\.\d+)?[smhd]?")  # `timeout 5`, `nice -n 10`
SEPARATOR_CHARS = set(";&|()\n")  # a token made only of these ends a command: `&&`, `;`, `|&`, `(`...
AGENT_ID = re.compile(r"agentId:\s*([0-9A-Za-z]+)")
SWITCH_NAME = re.compile(r"PTODO_REVIEW|CLAUDECODE")
NAMED_SWITCH = re.compile(r"(-{1,2}[A-Za-z-]*=?)?(PTODO_REVIEW|CLAUDECODE)(=.*)?", re.S)  # the name alone, after a flag (`-uNAME`, `--unset=NAME`), or `NAME=x`
NOISE_LEAD = " `*_>-"  # what a reviewer or a session may wrap a verdict line in (whitespace is already one space)
NOISE_TRAIL = " `*_"
VERDICT_HEAD = re.compile(r"(?i)^verdict[`*_]*:[`*_]*\s*")  # `**VERDICT:** HOLDS` and `VERDICT: HOLDS` are the same line
SHELL_EXPANDS = re.compile(r"[$`]")
RUNS_TEXT = re.compile(r"(?:\bs\.todo|\b(?:tn|todonauta)\s+todo)\s+done\b", re.IGNORECASE)  # the command's own words inside one word of another program's arguments
EXPANDED_ARGS = re.compile(r"[$`]|\{[^{}]*(?:,|\.\.)[^{}]*\}")  # what a shell expands in a word (`$F`, `$(...)`, `{a,b}`, `{1..3}`; single-quoted `$` and backticks are neutralized already): it can make a `--reviewed` the hook never sees
SHELL_C = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")  # the `-c` of a shell (`-c`, `-lc`, `-ec`)
BUDGET = 8.0  # seconds the hook may spend reading one command; its own timeout is 20 s, and a hook that times out lets the command run
RUNS_SHELL = ("Bash", "Monitor")  # tools whose `command` is a shell string (the plugin registers the hook for both)
REVIEW_TOOLS = None  # the names of the user's own tools that run a command; None: `review_tools` of config.toml, read only for a tool that is not in RUNS_SHELL (a test sets it)
COMMAND_FIELDS = ("command", "cmd")  # where such a tool's input holds the command: a string, or an argv list (a tool of the user's names it one way or the other)

PROCEDURE = (
    "The way: when the list's review is on, run `tn todo done \"<task text>\"` (no --reviewed): it prints the brief. Start a fresh "
    "reviewer with your Agent tool (a new subagent, not a fork) and give it a prompt with a `Task: <the task's text>` line and the "
    "sentence `Someone says this task is done. Your job is to show it is not.`, the places to look, and a last line of plain text "
    "`VERDICT: BROKEN - ...` or `VERDICT: HOLDS - ...`. Do not tell it your conclusion. On HOLDS run "
    "`tn todo done --reviewed '<its VERDICT line>' '<the task text>'` (single quotes, the line as the reviewer wrote it, or a prefix of "
    "it that has no `$` or backtick)."
)


class TooLong(Exception):
    """Reading this command took longer than BUDGET."""


_deadline = float("inf")  # set by decide()


def in_time() -> None:
    if time.monotonic() > _deadline:
        raise TooLong


def prog(word: str) -> str:
    """The program a word names, the way macOS runs it: its file system ignores case, so `S.TODO` and `/opt/bin/S.Todo` are `s.todo`, `BASH` is `bash`."""
    return os.path.basename(word).casefold()


@dataclass
class DoneCall:
    """One `s.todo done` found in a command."""

    selector: str | None = None
    verdict: str | None = None
    reviewed: bool = False
    unreadable: bool = False  # a shell script string that shlex cannot read: what it runs is unknown


@dataclass
class Reviewer:
    """An Agent call that qualifies as a reviewer, and what came back from it."""

    task: str
    reports: list[tuple[int, str]] = field(default_factory=list)  # (row index, report text): the row order says which is the latest


def neutralize(command: str) -> str:
    """Inside single quotes a shell expands nothing, so a `$` or a backtick there is text (a task that quotes `s.todo done` in backticks).
    They are swapped for private characters, so the substitution scan does not read them; `restore` puts them back where a shell reads the
    text again (`bash -c '...'`, `eval`, a pipe into a shell) and in the selector and verdict. Where a quote is in doubt nothing is swapped."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            out.append(ch.translate(SINGLE_QUOTED))
            quote = "" if ch == "'" else quote
        elif ch == "\\" and i + 1 < len(command):
            out.append(command[i : i + 2])  # the escaped character opens and closes nothing
            i += 1
        else:
            if ch == quote:
                quote = ""
            elif not quote and ch in "'\"":
                quote = ch
            out.append(ch)
        i += 1
    return "".join(out)


def restore(text: str) -> str:
    return text.translate(RESTORE)


def tokenize(command: str) -> list[str] | None:
    """The words of a shell command, operators apart; None when shlex cannot read it (an unbalanced quote)."""
    command = neutralize(command.replace("\\\n", ""))  # a backslash-newline continues the line: `s.todo done \<NL> --reviewed ...` is one command
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace = " \t\r"  # a newline separates commands, so it is no whitespace here
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return None


def segments(tokens: list[str]) -> list[tuple[str, list[str]]]:
    """(separator before it, words) for each simple command; `<(` and `>(` start one too."""
    out: list[tuple[str, list[str]]] = []
    seg: list[str] = []
    sep = ""
    for tok in tokens:
        if tok and (set(tok) <= SEPARATOR_CHARS or tok in ("<(", ">(")):
            if seg:
                out.append((sep, seg))
                seg, sep = [], tok
            else:
                sep += tok  # `|` then a newline: the pipe goes on
        else:
            seg.append(tok)
    if seg:
        out.append((sep, seg))
    return out


def split_redirects(seg: list[str]) -> tuple[list[str], list[str]]:
    """(words, here-strings): the segment without its redirections (`>f`, `2>&1`, `<in`, `<<EOF`) and the text after each `<<<`."""
    words: list[str] = []
    herestrings: list[str] = []
    i = 0
    while i < len(seg):
        tok = seg[i]
        if tok and set(tok) <= set("<>&"):
            if tok == "<<<" and i + 1 < len(seg):
                herestrings.append(seg[i + 1])
            if words and words[-1].isdigit():
                words.pop()  # the `2` of `2>&1`
            i += 2  # the operator and its target
            continue
        words.append(tok)
        i += 1
    return words, herestrings


def substitutions(word: str) -> list[str]:
    """The commands inside the `$(...)` of one word (`echo "$(s.todo done ...)"` runs them; the shell does it before `echo` prints)."""
    found: list[str] = []
    i = word.find("$(")
    while i >= 0:
        depth, j = 1, i + 2
        while j < len(word) and depth:
            depth += {"(": 1, ")": -1}.get(word[j], 0)
            j += 1
        found.append(word[i + 2 : j - 1 if depth == 0 else j])
        i = word.find("$(", i + 2)
    return found


def backtick_scripts(words: list[str]) -> list[str]:
    """The commands between backticks: inside one word (`"a `s.todo done` b"`) or across words (`` `s.todo done x` `` unquoted)."""
    scripts: list[str] = []
    i = 0
    while i < len(words):
        parts = words[i].split("`")
        if len(parts) > 2:
            scripts.extend(parts[1:-1:2])
        elif len(parts) == 2 and words[i].startswith("`"):
            j = next((k for k in range(i + 1, len(words)) if words[k].endswith("`")), None)
            if j is None:
                break  # no closing backtick anywhere after this one, so none after a later one either
            scripts.append(shlex.join([parts[1], *words[i + 1 : j], words[j].rstrip("`")]))
            i = j
        i += 1
    return scripts


def script_after(words: list[str], flag: int) -> str | None:
    """The script a shell runs for the `-c` at words[flag]: the first word after it that is not an option. Options may follow `-c`
    (`bash -c -e '...'`, `bash -c -- '...'`, `bash -c -o pipefail '...'`) and the shell still takes the next plain word as the script."""
    i = flag + 1
    while i < len(words):
        word = words[i]
        if word in ("--", "-"):  # both end the options (bash: "an argument of - is equivalent to --")
            i += 1
            break
        if word in ("-o", "+o", "-O", "+O"):
            i += 2  # takes a value: `-o pipefail`, `-O extglob`
        elif len(word) > 1 and word[0] in "-+":
            i += 1
        else:
            break
    return words[i] if i < len(words) else None


def nested_scripts(words: list[str], herestrings: list[str], printer: bool) -> list[str]:
    """The scripts a segment runs inside itself: `$(...)` and backticks always (`echo "$(s.todo done ...)"` runs them before echo prints),
    and unless it only prints, `bash -c '...'` with anything in front of it (`sudo`, `nohup`, `timeout 5`, `VAR=x`), `eval ...` and
    text fed to a shell (a here-string, or the output of the command before a pipe)."""
    scripts = [inner for word in words for inner in substitutions(word)] + backtick_scripts(words)
    if printer:
        return scripts
    evaled = False
    c_flags = [j for j, word in enumerate(words) if SHELL_C.fullmatch(word)]  # where a `-c` is: each shell word looks for the next one, so find them once (a run of 2000 `bash` words was quadratic)
    for i, tok in enumerate(words):
        name = prog(tok)
        if name in SHELLS:
            k = bisect.bisect_right(c_flags, i)
            script = script_after(words, c_flags[k]) if k < len(c_flags) else None
            if script is not None:
                scripts.append(restore(script))  # the inner shell reads what was single-quoted here as code
        elif name == "eval" and not evaled:
            evaled = True  # the first `eval` runs everything after it, later `eval` words included, and the script read again finds those: one script, not one per word
            scripts.append(restore(" ".join(words[i + 1 :])))
    if any(prog(t) in SHELLS for t in words):
        scripts.extend(restore(h) for h in herestrings)
    return list(dict.fromkeys(scripts))  # `bash bash bash -c '...'` names the same script once per shell word: read it once


def parse_done(args: list[str]) -> DoneCall:
    """The selector and the `--reviewed` value of what follows `s.todo done`; argparse's abbreviations (`--rev`) and `=V` included."""
    call = DoneCall()
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and len(arg) > 2:
            name, eq, value = arg.partition("=")
            if len(name) >= 3 and "--reviewed".startswith(name):
                call.reviewed = True
                if eq:
                    call.verdict = restore(value)
                elif i + 1 < len(args):
                    call.verdict = restore(args[i + 1])
                    i += 1
        elif arg.startswith("-") and len(arg) > 1:
            pass  # -h and the like
        elif call.selector is None:
            call.selector = restore(arg)
        i += 1
    return call


def done_at(seg: list[str]) -> tuple[int, int] | None:
    """(where `s.todo` or `tn` is, where the arguments of its `done` start) for the `done` a segment runs itself, with anything in front of it
    (`env`, `sudo`, `nohup`, `VAR=x`); None when the segment runs none."""
    for i, tok in enumerate(seg):
        name = prog(tok)
        if name == "s.todo" and seg[i + 1 : i + 2] == ["done"]:
            return i, i + 2
        if name in ("tn", "todonauta") and seg[i + 1 : i + 3] == ["todo", "done"]:
            return i, i + 3
    return None


def direct_call(seg: list[str]) -> DoneCall | None:
    at = done_at(seg)
    return parse_done(seg[at[1] :]) if at else None


def head_of(seg: list[str]) -> str:
    return prog(next((t for t in seg if not ASSIGNMENT.match(t)), ""))


def units(tokens: list[str]):
    """(words, here-strings, only-prints) of each simple command. A shell that a pipe feeds is given the text of the command before the pipe."""
    prev: list[str] = []
    for sep, raw in segments(tokens):
        words, herestrings = split_redirects(raw)
        if re.fullmatch(r"\|&?\n*", sep) and any(prog(t) in SHELLS for t in words):
            herestrings = herestrings + [" ".join(prev[1:])]  # `echo 's.todo done ...' | bash`, `| sudo bash`
        head = head_of(words)
        yield words, herestrings, head in PRINTERS and not (head == "printf" and "-v" in words)  # `echo s.todo done --reviewed x` only prints it; `printf -v NAME` assigns. Anything not listed is scanned: unknown means checked
        prev = words


def behind_foreign_program(seg: list[str]) -> bool:
    """True when a `done` the segment runs sits behind a program that is not known to pass its environment on (`ssh host s.todo done x`, `tmux
    send-keys s.todo done Enter`): that run may have no CLAUDECODE, and then even a plain `done` closes the task with no brief. Known: assignments,
    flags, numbers (`timeout 5`) and WRAPPERS. A flag's value that is a word (`sudo -u bob s.todo done`) counts as foreign: say it plainly."""
    at = done_at(seg)
    if not at:
        return False
    return any(
        not (ASSIGNMENT.match(tok) or (tok.startswith("-") and len(tok) > 1) or NUMBER.fullmatch(tok) or prog(tok) in WRAPPERS)
        for tok in seg[: at[0]]
    )


def expanded_args(seg: list[str]) -> bool:
    """True when the arguments of the `done` a segment runs hold something a shell expands (`s.todo done $F 'x'`, `"$@"`, `$(echo --reviewed=...)`,
    `{--reviewed=V,}`): the words `s.todo` gets are not these, so a `--reviewed` could be among them with nothing in the text to show it."""
    at = done_at(seg)
    return bool(at) and any(EXPANDED_ARGS.search(tok) for tok in seg[at[1] :])


def hides_done(seg: list[str], herestrings: list[str], scripts: list[str]) -> bool:
    """True when a word of the segment (or a here-string) holds the text of an `s.todo done` command that is neither a command word nor a script
    this hook reads: `ssh host 's.todo done x'`, `tmux send-keys 's.todo done x' Enter`, `python3 -c "...s.todo done..."`, `git commit -m '...'`.
    Whatever such a program does with the text (it may run it with no CLAUDECODE in its environment) is unknown, so the caller denies it.
    Not hidden: the text a `$(...)`, backticks, `bash -c`, `eval` or a here-string into a shell already carries (those scripts are read), the
    arguments of `s.todo` itself (`s.todo add 'x: s.todo done'` is task text, never run) and anything after a printer (the caller skips those)."""
    cut = len(seg)
    for i, tok in enumerate(seg):
        name = prog(tok)
        if name == "s.todo" or (name in ("tn", "todonauta") and seg[i + 1 : i + 2] == ["todo"]):
            cut = i + 1  # what follows is for s.todo: a task's text or a verdict, which `s.todo` does not run
            break
    for text in [*seg[:cut], *herestrings]:
        if restore(text) in scripts:
            continue
        for inner in [*substitutions(text), *backtick_scripts([text])]:
            text = text.replace(inner, "")  # that part is a script of its own, read by the caller
        if RUNS_TEXT.search(text.translate(UNQUOTE)):
            return True
    return False


def done_calls(tokens: list[str], depth: int = 0) -> list[DoneCall]:
    """Every `s.todo done` (or `tn todo done`) in the tokens, also inside `bash -c '...'`, `eval`, a here-string, a pipe into a shell, `$(...)` and backticks.
    Text that holds one and is not read as a command (an argument of `ssh`, `tmux`, `python3 -c`, a script nested deeper than two shells) is
    `unreadable`: the hook cannot tell what runs it, so it denies instead of letting it through."""
    calls: list[DoneCall] = []
    for seg, herestrings, printer in units(tokens):
        in_time()
        call = None if printer else direct_call(seg)
        if call:
            calls.append(call)  # no `continue`: its own arguments can hold another `done` (`s.todo done "$(s.todo done --reviewed ...)"`)
        scripts = nested_scripts(seg, herestrings, printer)
        if not printer and hides_done(seg, herestrings, scripts):
            calls.append(DoneCall(unreadable=True))
        for script in scripts:
            in_time()
            bare = script.translate(UNQUOTE).casefold()  # the inner shell joins `d""one` and `s.t\odo` before it runs them
            if not (re.search(r"\bdone\b", bare) and "todo" in bare):
                continue
            inner = tokenize(script) if depth < 2 else None  # nested deeper than two shells: not read, so not known
            if inner is None:
                calls.append(DoneCall(unreadable=True))
            else:
                calls.extend(done_calls(inner, depth + 1))
        if call and (behind_foreign_program(seg) or expanded_args(seg)):
            calls.append(DoneCall(unreadable=True))  # last: a claim inside it that fails says why, and one that holds is still denied here
    return calls


def sets_switch(tokens: list[str], depth: int = 0) -> bool:
    """True when the command touches PTODO_REVIEW or CLAUDECODE, also nested: any word that is the name itself, bare or after a flag or with
    `=` (`VAR=x`, `env -u VAR`, `env -uVAR`, `unset VAR`, `declare +x VAR`, `printf -v VAR`, `read VAR`, `for VAR in`), `env -i`, `exec -c`, and an
    expansion after `env` (`env $(cat f) s.todo done`). Words that merely contain the name stay allowed (a grep pattern, a commit message), and
    so does everything after the `done` verb: that is the task text and the verdict. In the words in front of the verb (`env -S '...'`) any
    mention counts.
    """
    for seg, herestrings, printer in units(tokens):
        in_time()
        if not printer:
            at = done_at(seg)
            before = seg[: at[0]] if at else seg
            env_at = exec_at = None  # only the first of each matters: a later one looks at a part of the same tail
            for i, tok in enumerate(before):
                if NAMED_SWITCH.fullmatch(tok) or (at and SWITCH_NAME.search(tok)):
                    return True
                name = prog(tok)
                if name == "env" and env_at is None:
                    env_at = i
                if name == "exec" and exec_at is None:
                    exec_at = i
            if env_at is not None and any(t in ("-", "--ignore-environment") or re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*", t) or "$" in t or "`" in t for t in before[env_at + 1 :]):
                return True  # env -i empties the environment, CLAUDECODE with it; an expansion after env can be `CLAUDECODE=`
            if exec_at is not None and any(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", t) for t in before[exec_at + 1 :]):
                return True  # exec -c runs the command with an empty environment
        if depth < 2:
            for script in nested_scripts(seg, herestrings, printer):
                inner = tokenize(script)
                if inner and sets_switch(inner, depth + 1):
                    return True
    return False


def clean(text: str) -> str:
    """A verdict line as compared: whitespace collapsed, markdown noise off both ends, `VERDICT:` spaced the same. Linear: no regex backtracking."""
    text = " ".join(text.split()).lstrip(NOISE_LEAD).rstrip(NOISE_TRAIL)
    return VERDICT_HEAD.sub("verdict: ", text).casefold()


def block_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def task_line(prompt: str) -> str | None:
    """The text of the first `Task: <text>` line of a prompt (indent allowed). Plain str methods: a regex here backtracks on a long line."""
    for line in prompt.split("\n"):
        line = line.strip(" \t")
        if line.startswith("Task:") and line[5:].strip(" \t"):
            return line[5:].strip(" \t")
    return None


def queued_report(row: dict) -> dict | None:
    """A background agent's report that the harness queued while the session was mid-turn: an `attachment` row of type `queued_command`
    whose own `origin` is a peer (the same harness-set field a user row carries). Returned as the user row the rest of the scan reads;
    any other attachment, and a `queue-operation` row (which has no origin), is not a report."""
    att = row.get("attachment")
    if not (isinstance(att, dict) and att.get("type") == "queued_command" and isinstance(att.get("origin"), dict)):
        return None
    prompt = att.get("prompt")
    return {"type": "user", "origin": att["origin"], "message": {"content": prompt if isinstance(prompt, str) else ""}}


def read_rows(path: str) -> list[dict]:
    """The user and assistant rows of a transcript JSONL that can matter, in order: a row that may launch a reviewer (`"Agent"`/`"Task"`), a
    peer report (`"peer"`) or one that names an id this scan saw launched. Every other line (a transcript is tens of MB) is not parsed."""
    rows: list[dict] = []
    ids: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not ('"Agent"' in line or '"Task"' in line or '"peer"' in line or any(i in line for i in ids)):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "attachment":
                row = queued_report(row)  # a report that landed while the session was mid-turn is an attachment, not a user row
                if row is None:
                    continue
            if not (isinstance(row, dict) and row.get("type") in ("user", "assistant")):
                continue
            content = (row.get("message") or {}).get("content")
            if row["type"] == "assistant" and isinstance(content, list):
                ids.extend(b["id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in AGENT_TOOLS and isinstance(b.get("id"), str))
            rows.append(row)
    return rows


def reviewers(rows: list[dict]) -> list[Reviewer]:
    """The reviewers of this transcript: Agent calls built from the brief, each with the reports that came back from it."""
    launched: dict[str, Reviewer] = {}  # tool_use id -> reviewer
    by_agent: dict[str, Reviewer] = {}  # agent id -> reviewer
    for index, row in enumerate(rows):
        content = (row.get("message") or {}).get("content")
        if row["type"] == "assistant" and isinstance(content, list):
            for block in content:
                if not (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in AGENT_TOOLS):
                    continue
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                prompt = inp.get("prompt")
                if str(inp.get("subagent_type", "")).lower() == "fork" or not isinstance(prompt, str) or BRIEF_MARKER not in prompt:
                    continue
                task = task_line(prompt)
                if task and isinstance(block.get("id"), str):
                    launched[block["id"]] = Reviewer(task=task)
            continue
        origin = row.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "peer":  # a background agent's report: set by the harness, not writable by Bash
            reviewer = by_agent.get(str(origin.get("from") or origin.get("senderTaskId") or ""))
            if reviewer:
                reviewer.reports.append((index, block_text(content) or str(origin.get("body") or "")))
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in launched):
                continue
            reviewer = launched[block["tool_use_id"]]
            text = block_text(block.get("content"))
            result = row.get("toolUseResult") if isinstance(row.get("toolUseResult"), dict) else {}
            agent_id = result.get("agentId") or (AGENT_ID.search(text).group(1) if AGENT_ID.search(text) else None)
            if isinstance(agent_id, str):
                by_agent[agent_id] = reviewer
            if not (result.get("isAsync") or result.get("status") == "async_launched" or text.startswith("Async agent launched")):
                reviewer.reports.append((index, text))  # a foreground agent: its tool result is the report
    return list(launched.values())


def verdict_line(report: str) -> str | None:
    """The last line of a report that starts with `VERDICT:`, cleaned; the report's own indent and markdown do not matter."""
    for line in reversed(report.splitlines()):
        line = clean(line)
        if line.startswith("verdict:"):
            return line
    return None


def check_claim(call: DoneCall, payload: dict) -> str | None:
    """The deny reason for one `done --reviewed`, or None when the transcript shows a reviewer that said HOLDS for this task."""
    selector = " ".join((call.selector or "").split())
    if call.unreadable:
        return (
            "tn review-gate sees the text `tn todo done` in this command but cannot read it as a command it can check: it is inside a program it "
            "does not model (`ssh`, `tmux send-keys`, `python3 -c`, `sed`, `git commit -m`...), inside a script with a quote that does not close "
            "or nested deeper than two shells, or the arguments of the `done` are expanded by the shell (`$F`, `\"$@\"`, `$(...)`, `{a,b}`, `xargs`), "
            "which can supply a `--reviewed` it does not see. Run `tn todo done --reviewed '<verdict>' '<task text>'` as a plain command, with no wrapper around "
            "it; to put the text in a commit message use `git commit -F <file>`. " + PROCEDURE
        )
    if not selector or selector.isdigit():
        return "tn review-gate: `tn todo done --reviewed` must name the task by its text, not by a number or by nothing: the reviewer's verdict is tied to a task's text. " + PROCEDURE
    verdict = call.verdict or ""
    if SHELL_EXPANDS.search(verdict):
        return "tn review-gate: the verdict has a `$` or a backtick, and a shell may expand it before `tn todo` sees it. Pass a prefix of the reviewer's VERDICT line that has none. " + PROCEDURE
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not os.path.isfile(path):
        return "tn review-gate cannot read this session's transcript, so it cannot see that a reviewer ran. " + PROCEDURE
    wanted = clean(verdict)
    task_key = " ".join(selector.split()).casefold()
    found = [r for r in reviewers(read_rows(path)) if task_key == " ".join(r.task.split()).casefold()]
    if not found:
        return (
            f"tn review-gate: no reviewer for the task `{selector[:80]}` in this session: none started from the brief, or its Task line is not "
            "that task's whole text (a piece of it is not enough: `tn todo` could resolve a piece to another task). " + PROCEDURE
        )
    verdicts = sorted((index, line) for r in found for index, report in r.reports for line in [verdict_line(report)] if line)
    if not verdicts:
        return "tn review-gate: the reviewer for this task has not reported yet (a background agent's report arrives as a message). Wait for it. " + PROCEDURE
    latest = verdicts[-1][1]  # the most recent verdict of any reviewer of this task: a later BROKEN undoes an earlier HOLDS
    if not re.match(r"verdict: holds\b", latest):
        return "tn review-gate: the latest reviewer verdict for this task is not HOLDS (BROKEN, or no HOLDS line): the task stays [-]. Fix what it found, then review again with a new reviewer. " + PROCEDURE
    if not re.match(r"verdict: holds\b", wanted) or not latest.startswith(wanted):
        return "tn review-gate: the --reviewed value is not the reviewer's latest VERDICT line (or a prefix of it that starts `VERDICT: HOLDS`). " + PROCEDURE
    return None


def review_tools() -> tuple[str, ...]:
    """The names of the user's own tools whose command is read besides Bash and Monitor: REVIEW_TOOLS, else `review_tools` of config.toml.
    A config.toml that cannot be read costs the hook only these tools (logged), never the call."""
    if REVIEW_TOOLS is not None:
        return tuple(REVIEW_TOOLS)
    try:
        from todonauta import delegate  # here: only a call of a tool that is not Bash or Monitor pays for the import and the file

        return tuple(delegate.settings()["review_tools"])
    except Exception as error:  # noqa: BLE001 - a hook problem never blocks a tool call
        log(f"config: review_tools not read: {error}")
        return ()


def shell_command(payload: dict) -> str | None:
    """The shell text a tool call runs: `command` of Bash and Monitor, and of each tool `review_tools` names (its `command` or `cmd`,
    an argv list joined with shlex.join); None for any other tool."""
    tool = payload.get("tool_name")
    inp = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if tool in RUNS_SHELL:
        return inp.get("command") if isinstance(inp.get("command"), str) else None
    if isinstance(tool, str) and tool in review_tools():
        for field_name in COMMAND_FIELDS:
            value = inp.get(field_name)
            if isinstance(value, str):
                return value
            if isinstance(value, list) and value and all(isinstance(word, str) for word in value):
                return shlex.join(value)
    return None


def decide(payload: dict) -> str | None:
    """The deny reason for this PreToolUse payload, or None to let it run."""
    if os.environ.get("REVIEW_GATE", "").lower() == "off":
        return None
    command = shell_command(payload)
    if command is None:
        return None
    tokens = tokenize(command)
    if tokens is None:  # shlex cannot read it (a heredoc with an apostrophe, say): deny only what looks like the claim itself
        if re.search(r"\bs\.todo\s+done\b", command, re.IGNORECASE) and re.search(r"--rev", command):
            return (
                "tn review-gate cannot read this command: a quote is not closed (an apostrophe in the verdict closes its single quotes: cut the "
                "verdict before it, a prefix of the line is enough). Run `tn todo done --reviewed '<verdict>' '<task text>'` as a plain command. " + PROCEDURE
            )
        return None
    global _deadline
    _deadline = time.monotonic() + BUDGET
    try:
        calls = done_calls(tokens)
        if not calls:
            return None
        switched = sets_switch(tokens)
    except TooLong:  # a command this slow to read is not read: if it names the command, deny it (the hook's own timeout would let it run)
        if "todo" in command.translate(UNQUOTE).casefold() and "done" in command.translate(UNQUOTE).casefold():
            return (
                "tn review-gate could not finish reading this command in time (a long run of `eval`, `bash -c` or `$(...)`), and it names `tn todo done`, "
                "so it is not run. Run `tn todo done --reviewed '<verdict>' '<task text>'` as a short plain command. " + PROCEDURE
            )
        return None
    if switched:
        return (
            "tn review-gate: a `tn todo done` command may not set or unset PTODO_REVIEW or CLAUDECODE: those switches are the user's, "
            "and setting one here skips the review gate. Run `tn todo done` plainly. " + PROCEDURE
        )
    for call in calls:
        if call.reviewed or call.unreadable:
            reason = check_claim(call, payload)
            if reason:
                return reason
    return None


def log(text: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def hook() -> int:
    try:
        payload = json.load(sys.stdin)
        reason = decide(payload)
        if reason:
            log(f"deny session={payload.get('session_id', '?')} {reason[:140]!r}")
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }
                )
            )
    except Exception:  # noqa: BLE001 - a hook bug must never block a tool call
        log("error " + traceback.format_exc().replace("\n", " | "))
    return 0


DESCRIPTION = """\
Claude Code's PreToolUse hook that backs `tn todo done --reviewed` with a check
of the session's transcript: the call is denied unless a fresh reviewer agent,
started from the brief `tn todo done` prints, answered VERDICT: HOLDS for that
very task. Every other command passes untouched.

The plugin runs it on each Bash and Monitor call, with the hook's JSON on
stdin; --check shows what it would do with one command.

To gate a tool of your own that runs commands too (an MCP tool, say), do two
things. Name it in ~/.config/todonauta/config.toml:

  review_tools = ["<the tool's name>"]

and add a PreToolUse hook to Claude Code's settings.json whose matcher is that
name and whose command is `todonauta review-gate`: the plugin's own matcher is
Bash|Monitor. The command is read from the tool's `command` or `cmd` input, a
string or a list of words.

Set REVIEW_GATE=off in Claude Code's own environment to switch it off. Denials
and errors are logged to $XDG_STATE_HOME/todonauta/review_gate.log
(~/.local/state/todonauta/review_gate.log)."""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tn review-gate", description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", metavar="CMD", help="print allow or deny: REASON for this Bash command (exit 1 on deny), and stop")
    ap.add_argument("--transcript", metavar="FILE", help="the session transcript (JSONL) that --check reads")
    args = ap.parse_args(argv)
    if args.check is None:
        return hook()
    reason = decide({"tool_name": "Bash", "tool_input": {"command": args.check}, "transcript_path": args.transcript})
    print(f"deny: {reason}" if reason else "allow")
    return 1 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
