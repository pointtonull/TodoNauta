#!/usr/bin/env python3
"""Move tasks from the personal todo list to the project they name.

A task `- [ ] Aurelian: fix sync downtimes` in the personal todo list belongs
to the project `Aurelian` when the projects folder (`projects_dir` in
config.toml, see `settings`) holds an `Aurelian` folder. It leaves the personal list and queues `fix sync downtimes`
in that project's inbox, `todo.d/` next to its TODO.md (`s.todo add --inbox`): Current for
a task from `# Current`, else Backlog. It never edits an existing TODO.md of the project: that
file may be open in nvim or being changed by a Claude session, and a read-modify-write from here
would lose one of the two edits. `s.todo` is the list's owner and merges the inbox the next
time it changes the list (or on `s.todo import`); the head and the hooks say "+ N waiting
in todo.d/" until then. The personal list's own todo.d/ works the same way.

The label before the first ": " names the project, case-insensitively: any folder
under the roots, the same set `proj` lists, or an alias: the project's TODO.md may open with a
front matter block (`---`, `project: TodoNauta`, `aliases: TN, tn2`, `---`) and `TN: x` then
routes like `TodoNauta: x` (TodoNauta ADR-012). A folder name beats an alias, and an alias that
two projects claim routes nowhere: its tasks stay and --dry-run names the two. A project with no
TODO.md has no aliases, and gets one, an empty
list (`s.todo init --here`), before the task is queued in it (ADR-009 in TodoNauta's
docs/decisions.md; it used to be skipped). The ,mtt nvim
macro runs this first (lua/todo_delegate.lua); it is a filter, like the other t.*:

  t.delegate < todo.md                 stdout: the list without the moved tasks;
                                       stderr: one line saying what moved
  t.delegate --dry-run < todo.md       stdout: what would move and what stays (and the lists it
                                       would create); writes nothing

Only `[ ]` tasks in `# Current` and `# Backlog` are touched (the list ends at the
first other heading: the dated snapshots below are history). Left in place, and
named by --dry-run:
  - `[-]`, `[x]` and `[f]` tasks (in progress, or history);
  - a task that ends in a glued "+" (`backups+`) or has "+:" (kept from the days the
    personal list respawned those; a task that ends in a lone " +" is exploratory,
    ADR-017, and moves like any other);
  - a label with "!" (`Aurelian!!: x`): the "!" count is the priority the sorter
    ranks by, so the line moves whole, label included, instead of losing it.

Safe to run twice: a task already open, started or blocked in the project (same text) is only removed
from the personal list, and queueing the same task again replaces its inbox file, so
undoing the edit in nvim and running again adds no copy. A task whose `s.todo add
--inbox` fails stays in the list and is named on stderr. Exit 1 and nothing on stdout
when the input cannot be processed.

`s.todo delegate` (nvim's ,mtt on a project's TODO.md) applies the same rules to a project
list and loads this file for settings, PROJECT_ROOTS, scan_projects, find_projects, LABEL_RE and is_recurring:
keep those names.
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
S_TODO = (sys.executable, "-m", "todonauta", "todo")  # what runs `tn todo`; a test may point it at a script instead
FILENAME = "TODO.md"
LIVE_SECTIONS = ("Current", "Backlog")
SETTINGS = ("projects_dir", "personal_list", "rules_file", "new_tab_color", "sorter", "local_llm", "review_tools")  # the keys config.toml may hold


def settings(home=None):
    """{key: Path, None, bool or list}: the user's settings, from `todonauta/config.toml` in $XDG_CONFIG_HOME (default `~/.config`).

    projects_dir   the folder whose sub-folders are the projects (default ~/Documents/Projects)
    personal_list  the personal list (default the Main project's TODO.md, in projects_dir)
    rules_file     the workflow rules the SessionStart hook names to Claude (default none: it names none)
    new_tab_color  true: `tn new` also writes an `.envrc` with an iTerm2 tab colour of its own (default false; ADR-060)
    sorter         the command `s.todo sort` and `add --sorted` run to rank tasks (default none: both are off; ADR-063's
                   amendment of 2026-12-09) and `tn ask` runs, with `--format image`, for a question whose options are
                   pictures (default none: they stay in the form; ADR-076)
    local_llm      the command the similar-task check runs for PTODO_SIMILAR=local or auto (default none: it falls through)
    review_tools   the names of tools besides Bash and Monitor whose command `tn review-gate` reads (default none; ADR-068's
                   amendment of 2026-12-10)

    A path is absolute or starts with `~`, read as `home` (default: the user's), and the file is looked for under
    `home` too, so a test that moves HOME moves both. No file is the defaults; a broken one is a ValueError naming it (TodoNauta
    ADR-063).
    """
    home = Path(home) if home else Path.home()
    path = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "todonauta" / "config.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    import tomllib  # here, not at the top: only a run that reads the settings pays for it

    try:
        given = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: {error}") from None
    unknown = sorted(given.keys() - set(SETTINGS))
    if unknown:
        raise ValueError(f"{path}: unknown setting {', '.join(unknown)}; the known ones are {', '.join(SETTINGS)}")

    def path_of(key):
        value = given.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not (value.startswith("/") or value == "~" or value.startswith("~/")):
            raise ValueError(f"{path}: {key} must be an absolute path or start with ~/, not {value!r}")
        return home / value[2:] if value.startswith("~") else Path(value)

    new_tab_color = given.get("new_tab_color", False)
    if not isinstance(new_tab_color, bool):
        raise ValueError(f"{path}: new_tab_color must be true or false, not {new_tab_color!r}")

    review_tools = given.get("review_tools", [])
    if not isinstance(review_tools, list) or not all(isinstance(name, str) and name for name in review_tools):
        raise ValueError(f'{path}: review_tools must be a list of tool names, like ["name"], not {review_tools!r}')

    projects = path_of("projects_dir") or home / "Documents" / "Projects"
    return {
        "projects_dir": projects,
        "personal_list": path_of("personal_list") or projects / "Main" / FILENAME,
        "rules_file": path_of("rules_file"),
        "new_tab_color": new_tab_color,
        "sorter": path_of("sorter"),
        "local_llm": path_of("local_llm"),
        "review_tools": review_tools,
    }


PROJECT_ROOTS = [settings(HOME)["projects_dir"]]  # a list: scan_projects takes several, the first winning a name clash

HEADING_RE = re.compile(r"^# (.+?)\s*$")
OPEN_RE = re.compile(r"^- \[ \] (.*?)\s*$")
UNFINISHED_RE = re.compile(r"^- \[[ \-b]\] (.*?)\s*$")  # [ ] open, [-] started, [b] blocked: work still to do, so a copy there is a repeat
LABEL_RE = re.compile(r"^(?P<label>[^:]+?)(?P<bangs>!*): (?P<body>\S.*)$")


def folders(roots):
    """{casefolded folder name: folder} of the projects: every folder under the roots (as `proj` lists them), a TODO.md or not."""
    found = {}
    for root in roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                found.setdefault(entry.name.casefold(), entry)
    return found


HEADER_MAX = 50  # lines: a front matter that is not closed by then is ordinary text (ADR-003), and a stray file cannot be read whole


def aliases_of(folder, fold=True):
    """The aliases the project's TODO.md front matter names, casefolded: `aliases: TN, tn2` (ADR-003 format, TodoNauta ADR-012).

    Only the `---` block at the top is read, and a missing, unreadable or non-UTF-8 list means no aliases: this runs over every
    project on each delegation, and one bad file must not stop `,mtt`. An alias cannot hold a ":" (the label ends there).
    `fold=False` keeps the case as written, for `proj`'s picker to show (matching is casefolded either way).
    """
    try:
        with open(folder / FILENAME, encoding="utf-8") as handle:
            head = [line.rstrip("\r\n") for _, line in zip(range(HEADER_MAX), handle)]
    except (OSError, UnicodeDecodeError):
        return []
    if not head or head[0] != "---":
        return []
    close = next((i for i in range(1, len(head)) if head[i] == "---"), None)
    if close is None:
        return []
    for line in head[1:close]:
        key, sep, value = line.partition(":")
        if sep and key.strip() == "aliases":
            names = (name.strip().strip('"').strip() for name in value.strip().strip('"').split(","))
            return [name.casefold() if fold else name for name in names if name and ":" not in name]
    return []


def scan_projects(roots):
    """-> (routes, clashes): the labels that name a project, and the aliases that cannot.

    `routes` is {casefolded label: folder}: each folder name, then each project's aliases. A folder name always beats an alias, and an
    alias also claimed by another project routes nowhere (`clashes` is {alias: [folder names]} for those: a task with that label
    stays in the list and `--dry-run` says why). Two names for the same folder (a symlink) are one project, not a clash.
    """
    routes = folders(roots)
    claims = {}  # alias -> {resolved folder: folder}
    for folder in list(routes.values()):
        for alias in aliases_of(folder):
            if alias not in routes:
                claims.setdefault(alias, {})[folder.resolve()] = folder
    clashes = {}
    for alias, owners in claims.items():
        if len(owners) == 1:
            routes[alias] = next(iter(owners.values()))
        else:
            clashes[alias] = sorted(f.name for f in owners.values())
    return routes, clashes


def find_projects(roots):
    """{casefolded label: folder} for `classify`: the folders under the roots (as `proj` lists them), then their front matter aliases."""
    return scan_projects(roots)[0]


def has_list(folder):
    return (folder / FILENAME).is_file()


def is_recurring(text):
    """True for a task that stays in its list although its label names a project: `+:` in it, or a glued `+` at the end.

    A task that ends in a lone `+` after a space is exploratory (ADR-017), a task like any other: it is no recurring one, so it
    moves and the project it names explores it. `todo.exploratory` owns that shape, so the two rules cannot drift apart.
    """
    from todonauta.todo import exploratory  # here, not at the top: todo.py loads this file on each hook event, and few texts end in "+"

    if "+:" not in text and not text.endswith("+"):
        return False
    return not exploratory(text)


def classify(lines, projects, clashes=None):
    """-> (candidates, left): what would move and what stays although it names a project.

    A candidate is {idx, project, section, text (what gets added), line}; `left` is
    [(reason, line)]. `clashes` is `scan_projects`' second value: a label in it is an alias two
    projects claim, so its tasks stay, with the reason named.
    """
    candidates, left = [], []
    section = None
    for i, line in enumerate(lines):
        heading = HEADING_RE.match(line)
        if heading:
            if heading.group(1) not in LIVE_SECTIONS:
                break  # the dated snapshots start here
            section = heading.group(1)
            continue
        task = OPEN_RE.match(line)
        if section is None or not task:
            continue
        label = LABEL_RE.match(task.group(1))
        name = label and label.group("label").strip().casefold()
        project = label and projects.get(name)
        if not project:
            if clashes and name in clashes:
                left.append((f"alias {name!r} is claimed by {' and '.join(clashes[name])}", line))
            continue
        if is_recurring(task.group(1)):
            left.append(("recurring", line))
        else:
            text = task.group(1) if label.group("bangs") else label.group("body")
            candidates.append({"idx": i, "project": project, "section": section, "text": text, "line": line})
    return candidates, left


def open_texts(folder):
    """Texts of the unfinished ([ ], [-] or [b]) top-level tasks in the project's TODO.md; none when it has no list yet.

    The list is read with `todo.read_lines`, as every `tn todo` verb reads it: split at \\n only, and a file that is not UTF-8 a
    NotUTF8 naming the line. Raises OSError or ValueError (NotUTF8 is one) when the list cannot be read: `delegate` keeps that
    project's tasks and names the error.
    """
    from todonauta.todo import read_lines  # here, not at the top: todo.py loads this file on each hook event, and most runs read no project list

    texts = set()
    if not has_list(folder):
        return texts
    for line in read_lines(folder / FILENAME):
        match = UNFINISHED_RE.match(line)
        if match:
            texts.add(match.group(1))
    return texts


def s_todo(*args):
    """The command line of `tn todo <args>`."""
    base = S_TODO if isinstance(S_TODO, (list, tuple)) else (str(S_TODO),)
    return [*base, *args]


def create_list(folder):
    """Make the project's empty TODO.md with `s.todo init --here` (s.todo owns the format); the error text, or None when it worked.

    --here: `init` alone writes at the git root, which for a folder inside some other repository is not this folder.
    """
    res = subprocess.run(s_todo("init", "--here"), cwd=folder, capture_output=True, text=True)
    if res.returncode != 0:
        return (res.stderr or res.stdout).strip() or f"tn todo init exited {res.returncode}"
    return None


def add_to_project(folder, section, text):
    """Queue the task in the project's todo.d/ with `s.todo add --inbox`; the error text, or None when it worked.

    `--no-limit`: the task is one the user wrote, moved as it is. `s.todo add` refuses lines over 200 characters (that rule is
    for what Claude adds), and changing the text would break the dedupe on it.
    """
    cmd = s_todo("add", "--inbox", "--no-limit", *(["--current"] if section == "Current" else []), "--", text)
    res = subprocess.run(cmd, cwd=folder, capture_output=True, text=True)
    if res.returncode != 0:
        return (res.stderr or res.stdout).strip() or f"tn todo exited {res.returncode}"
    return None


def delegate(lines, projects, created=None):
    """Move the candidates. -> (new lines, moved {name: n}, failed [(line, error)], left).

    `created`: a list that gets the name of each project whose empty TODO.md this call made (it had none).
    """
    candidates, left = classify(lines, projects)
    known = {}  # project folder -> open texts, kept current as tasks are added
    gone, moved, failed = set(), {}, []
    for task in candidates:
        folder = task["project"]
        if not has_list(folder):  # a project with no list yet: make it before queueing the task in it
            error = create_list(folder)
            if error:
                failed.append((task["line"], error))
                continue
            if created is not None:
                created.append(folder.name)
        if folder not in known:
            try:
                known[folder] = open_texts(folder)
            except (OSError, ValueError) as exc:  # a list that cannot be read (not UTF-8...): its tasks stay, the others still move
                failed.append((task["line"], str(exc)))
                continue
        texts = known[folder]
        if task["text"] not in texts:
            error = add_to_project(folder, task["section"], task["text"])
            if error:
                failed.append((task["line"], error))
                continue
            texts.add(task["text"])
        gone.add(task["idx"])
        moved[folder.name] = moved.get(folder.name, 0) + 1
    if not gone:
        return list(lines), moved, failed, left
    out = []
    for i, line in enumerate(lines):
        if i in gone or (not line.strip() and out and not out[-1].strip()):
            continue  # a removed task, or a blank line a removal left doubled
        out.append(line)
    return out, moved, failed, left


def summary(moved, failed, created=()):
    parts = []
    if moved:
        detail = ", ".join(f"{name} {n}" for name, n in moved.items())
        news = f" (created TODO.md in {', '.join(created)})" if created else ""  # one line: nvim notifies it as it is
        parts.append(f"delegated {sum(moved.values())}: {detail}{news}")
    elif created:  # a list was made but no task went into it: say so, next to the failure
        parts.append(f"created TODO.md in {', '.join(created)}")
    for line, error in failed:
        parts.append(f"failed {line[6:60]!r}: {error.splitlines()[0] if error else 'error'}")
    return "\n".join(parts)


def preview(lines, projects, clashes=None):
    candidates, left = classify(lines, projects, clashes)
    if not candidates and not left:
        return "nothing to delegate"
    out = []
    if candidates:
        by_project = {}
        for task in candidates:
            by_project.setdefault(task["project"].name, []).append(task)
        out.append(f"would move {len(candidates)} tasks to {len(by_project)} projects:")
        for name, tasks in by_project.items():
            new = "" if has_list(tasks[0]["project"]) else ", no TODO.md yet: it would be created"
            out.append(f"{name} ({len(tasks)}{new})")
            out += [f"  [{t['section']}] {t['text']}" for t in tasks]
    if left:
        out.append(f"would leave {len(left)} in place:")
        out += [f"  ({reason}) {line[6:]}" for reason, line in left]
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print what would move, write nothing")
    parser.add_argument("file", nargs="?", default="-", help="the list to read (default: stdin)")
    args = parser.parse_args(argv)

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        lines = text.splitlines()
        projects, clashes = scan_projects(PROJECT_ROOTS)
        if args.dry_run:
            print(preview(lines, projects, clashes))
            return 0
        created = []
        out, moved, failed, _ = delegate(lines, projects, created)
    except Exception as exc:  # nothing on stdout: the caller (nvim) must leave the buffer alone
        print(f"t.delegate: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write("\n".join(out) + ("\n" if text.endswith("\n") else ""))
    report = summary(moved, failed, created)
    if report:
        print(report, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
