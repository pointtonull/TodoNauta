"""`tn ask --setup`: switch the response form on in Claude Code with one command (ADR-040, ADR-052). Stdlib only.

It writes two things into Claude Code's user settings (`$CLAUDE_CONFIG_DIR/settings.json`, else
`~/.claude/settings.json`) and leaves the rest of the file as it was:

  - under `env`: TN_ASK_SPLIT, the command that opens the form in a split, and TN_ASK_KEYS when keys are given;
  - under `hooks.PreToolUse`: an entry of its own, matcher `AskUserQuestion`, that runs `<path to tn> ask --hook`.

Running it again changes nothing. Before each change the file is copied to `settings.json.tn-ask.bak`. `--teardown`
takes out the hook and the two variables and nothing else. A file that is not JSON is refused and left alone.
"""

from __future__ import annotations

import copy
import difflib
import itertools
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from todonauta.ask import openers, session

MATCHER = "AskUserQuestion"
HOOK_ARGS = "ask --hook"
HOOK_TIMEOUT = 10
ENV_KEYS = ("TN_ASK_SPLIT", "TN_ASK_KEYS")
BACKUP_SUFFIX = ".tn-ask.bak"


class SetupError(Exception):
    """The settings cannot be changed safely: nothing was written."""


@dataclass
class Plan:
    path: Path
    old: str | None  # the file's text, None when it does not exist yet
    new: str
    notes: list[str] = field(default_factory=list)  # what was done, one line each
    warnings: list[str] = field(default_factory=list)  # what is still missing

    @property
    def changed(self) -> bool:
        return self.new != (self.old or "")

    def diff(self) -> str:
        return "".join(difflib.unified_diff((self.old or "").splitlines(True), self.new.splitlines(True),
                                            f"{self.path} (now)", f"{self.path} (after)"))


def settings_path(env=os.environ) -> Path:
    base = env.get("CLAUDE_CONFIG_DIR")
    path = (Path(base).expanduser() if base else Path.home() / ".claude") / "settings.json"
    return path.resolve() if path.is_symlink() else path  # a dotfile manager's link stays a link


def load(path: Path) -> tuple[dict, str | None]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}, None
    except OSError as bad:
        raise SetupError(f"cannot read {path}: {bad}")
    if not text.strip():
        return {}, text
    try:
        settings = json.loads(text)
    except ValueError as bad:
        raise SetupError(f"{path} is not valid JSON ({bad}); fix it or move it away, nothing was changed")
    if not isinstance(settings, dict):
        raise SetupError(f"{path} does not hold a JSON object; nothing was changed")
    return settings, text


@dataclass(frozen=True)
class Layout:
    """How a settings file is written: Claude Code writes `"key": value`; Apple's JSON writer, `"key" : value`, sorted
    keys and `\\/` for a slash. The file is written back in its own layout, so the diff is only the change."""
    indent: int = 2
    sort_keys: bool = False
    colon: str = ": "
    slashes: bool = False  # `\/`
    ascii: bool = False  # `í`
    newline: bool = True  # at the end of the file

    def dump(self, settings: dict) -> str:
        text = json.dumps(settings, indent=self.indent, sort_keys=self.sort_keys, separators=(",", self.colon),
                          ensure_ascii=self.ascii)
        if self.slashes:  # a `/` can only be inside a string, where JSON lets it be escaped
            text = text.replace("/", "\\/")
        return text + "\n" if self.newline else text


def layout_of(settings: dict, old: str | None) -> tuple[Layout, bool]:
    """The layout that writes `settings` back as `old`, and True; or a best guess and False when none does."""
    if not old or not old.strip():
        return Layout(), True
    indent = 2
    for line in old.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(stripped) < len(line):
            indent = len(line) - len(stripped)
            break
    newline = old.endswith("\n")
    for sort_keys, colon, slashes, ascii_ in itertools.product((True, False), (": ", " : "), (False, True), (False, True)):
        layout = Layout(indent, sort_keys, colon, slashes, ascii_, newline)
        if layout.dump(settings) == old:
            return layout, True
    return Layout(indent, False, " : " if '" : ' in old else ": ", "\\/" in old, False, newline), False


def dump(settings: dict, old: str | None, original: dict | None = None) -> tuple[str, bool]:
    """The new settings as text in the old file's layout (read from `original`, the settings `old` holds), and whether
    that layout was matched exactly."""
    layout, exact = layout_of(original if original is not None else settings, old)
    return layout.dump(settings), exact


REFORMATTED = ("the file's layout is not one this can write back exactly, so its spacing changes too (the settings do "
               "not); run with --dry-run to see the whole diff")


def is_ours(hook: object) -> bool:
    return isinstance(hook, dict) and str(hook.get("command", "")).rstrip().endswith(HOOK_ARGS)


def pre_tool_use(settings: dict, create: bool) -> list | None:
    hooks = settings.get("hooks")
    if hooks is None and not create:
        return None
    if hooks is None:
        hooks = settings["hooks"] = {}
    if not isinstance(hooks, dict):
        raise SetupError("`hooks` in the settings is not an object; nothing was changed")
    entries = hooks.get("PreToolUse")
    if entries is None and not create:
        return None
    if entries is None:
        entries = hooks["PreToolUse"] = []
    if not isinstance(entries, list):
        raise SetupError("`hooks.PreToolUse` in the settings is not a list; nothing was changed")
    return entries


def add_hook(settings: dict, command: str) -> str:
    entries = pre_tool_use(settings, create=True)
    assert entries is not None  # create=True always gives a list
    for entry in entries:
        for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
            if is_ours(hook):
                if hook.get("command") == command and entry.get("matcher") == MATCHER:
                    return "the hook is already there"
                hook.update({"type": "command", "command": command})
                hook.setdefault("timeout", HOOK_TIMEOUT)
                entry["matcher"] = MATCHER
                return f"the hook now runs {command}"
    entries.append({"matcher": MATCHER, "hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]})
    return f"added the hook: PreToolUse, {MATCHER}, {command}"


def remove_hook(settings: dict) -> str:
    entries = pre_tool_use(settings, create=False)
    if not entries:
        return "no hook to take out"
    removed = 0
    for entry in list(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            continue
        kept = [hook for hook in entry["hooks"] if not is_ours(hook)]
        removed += len(entry["hooks"]) - len(kept)
        if len(kept) < len(entry["hooks"]):
            if kept:
                entry["hooks"] = kept
            else:
                entries.remove(entry)
    if not entries:
        del settings["hooks"]["PreToolUse"]
        if not settings["hooks"]:
            del settings["hooks"]
    return "took out the hook" if removed else "no hook to take out"


def plan_setup(env=os.environ, split: str | None = None, keys: str | None = None, own: str | None = None) -> Plan:
    """`own` is the command that runs this tn (`session.own_command()`), not the `tn` first on PATH, which can be
    another program: the hook and the built-in opener run it by that path."""
    path = settings_path(env)
    original, old = load(path)
    settings = copy.deepcopy(original)
    if "env" in settings and not isinstance(settings["env"], dict):
        raise SetupError("`env` in the settings is not an object; nothing was changed")
    variables = settings.setdefault("env", {})
    notes, warnings = [], []

    command = f"{own or session.own_command()} {HOOK_ARGS}"
    notes.append(add_hook(settings, command))

    if split:
        notes.append(f"TN_ASK_SPLIT is already {split}" if variables.get("TN_ASK_SPLIT") == split
                     else f"TN_ASK_SPLIT: {split}")
        variables["TN_ASK_SPLIT"] = split
    elif variables.get("TN_ASK_SPLIT"):
        notes.append(f"TN_ASK_SPLIT is kept: {variables['TN_ASK_SPLIT']}")
    elif env.get("TN_ASK_SPLIT"):
        variables["TN_ASK_SPLIT"] = env["TN_ASK_SPLIT"]
        notes.append(f"TN_ASK_SPLIT, taken from this shell: {env['TN_ASK_SPLIT']}")
    elif openers.detect(env):
        builtin = f"{command.removesuffix(HOOK_ARGS)}ask --open auto"
        variables["TN_ASK_SPLIT"] = builtin
        notes.append(f"TN_ASK_SPLIT: {builtin} (the built-in opener: a split of tmux or iTerm2, whichever Claude Code "
                     "runs in)")
    else:
        warnings.append("no way to open the form in a split was found, so the hook lets every dialog through for now. "
                        "Run this again from tmux or iTerm2 for the built-in opener, or with --split '<command>': a "
                        "command that runs its last argument in a new pane and returns when that pane is closed")
    if keys is not None:
        if keys.strip():
            notes.append(f"TN_ASK_KEYS is already {keys.strip()}" if variables.get("TN_ASK_KEYS") == keys.strip()
                         else f"TN_ASK_KEYS: {keys.strip()}")
            variables["TN_ASK_KEYS"] = keys.strip()
        else:
            variables.pop("TN_ASK_KEYS", None)
            notes.append("TN_ASK_KEYS taken out (Enter still toggles a mark)")
    if not variables:
        del settings["env"]
    return finish(Plan(path, old, "", notes, warnings), settings, original)


def finish(plan: Plan, settings: dict, original: dict) -> Plan:
    """Fill in the plan's new text; say so when the file's own layout cannot be kept and the settings change."""
    if settings == original:
        plan.new = plan.old or ""
        return plan
    plan.new, exact = dump(settings, plan.old, original)
    if not exact:
        plan.notes.append(REFORMATTED)
    return plan


def plan_teardown(env=os.environ) -> Plan:
    path = settings_path(env)
    original, old = load(path)
    if old is None:
        return Plan(path, None, "", ["there is no settings file: nothing to take out"])
    settings = copy.deepcopy(original)
    notes = [remove_hook(settings)]
    variables = settings.get("env")
    if isinstance(variables, dict):
        gone = [key for key in ENV_KEYS if variables.pop(key, None) is not None]
        if gone:
            notes.append("took out " + " and ".join(gone))
        if not variables:
            del settings["env"]
    return finish(Plan(path, old, "", notes), settings, original)


def write(plan: Plan) -> Path | None:
    """Write the plan if the file still says what it said when planned; the backup's path, or None for a new file."""
    path = plan.path
    now = path.read_text() if path.exists() else None
    if now != plan.old:
        raise SetupError(f"{path} changed while this ran (Claude Code writes it too); run this again")
    backup = None
    if plan.old is not None:
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as out:
            out.write(plan.new)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return backup


def run(teardown: bool, dry_run: bool, env=os.environ, split: str | None = None, keys: str | None = None,
        say=print, own: str | None = None) -> int:
    """`tn ask --setup` or `--teardown`: 0 done (or nothing to do), 2 refused."""
    try:
        plan = plan_teardown(env) if teardown else plan_setup(env, split, keys, own)
        verb = "--teardown" if teardown else "--setup"
        say(f"tn ask {verb}: {plan.path}")
        for note in plan.notes:
            say(f"  {note}")
        if not plan.changed:
            say("  nothing to change")
        elif dry_run:
            say("  dry run, nothing written; the change would be:")
            say(plan.diff().rstrip("\n"))
        else:
            backup = write(plan)
            if backup:
                say(f"  the file as it was is in {backup}")
            if teardown:
                say("Done: new Claude Code sessions show their dialogs again.")
            else:
                say("Done: start a new Claude Code session for it to take effect (if Claude Code asks you to review "
                    "the new hook, in /hooks, accept it).")
        for warning in plan.warnings:
            say(f"Missing: {warning}.")
        return 0
    except SetupError as bad:
        say(f"tn ask: {bad}")
        return 2
