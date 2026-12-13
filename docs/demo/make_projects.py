#!/usr/bin/env python3
"""Make a throwaway HOME with made-up projects for the picker demo (picker.tape).

    make_projects.py HOME     e.g. /tmp/tn-demo; a HOME this script made is deleted and made again

HOME/Documents/Projects gets six projects that fill every column of the picker: tasks in progress, blocked and open, tasks
done since Monday, an inbox file, git history over 16 weeks, a dirty tree, commits the upstream lacks, a project with no git
(Claude Code sessions only) and one with no TODO.md. Dates are relative to today, so a rerun looks the same. git runs with
no global or system config, so none of the caller's hooks or settings touch these repositories.
"""

import os
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

DAY = 86400
NOW = time.time()
TODAY = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
MONDAY = TODAY - timedelta(days=TODAY.weekday())
MARKER = ".tn-demo"  # what lets a rerun delete HOME

# name: (purpose, the TODO.md before Monday, the tasks marked [x] since, the commits over 16 weeks, dirty files, unpushed)
PROJECTS = {
    "api-server": (
        "A small REST API for a reading list.",
        """# Current

- [-] api: pagination: add cursors to the list endpoint
- [-] docs: install: say which Python it needs
- [b] ci: cache the dependencies
- [ ] api: rate limits
- [ ] api: auth: rotate the signing key

# Backlog

- [ ] api: errors: one shape for every response
- [ ] web: dark mode
- [ ] api: search: match titles by prefix
""",
        ["api: auth: rotate the signing key"],
        40, 3, 2,
    ),
    "blog": (
        "A static blog built from Markdown files.",
        """# Current

- [-] posts: draft the year in review
- [ ] theme: bigger code blocks
- [ ] feed: add an Atom feed

# Backlog

- [ ] build: check the links before publishing
- [ ] posts: tag pages
""",
        ["theme: bigger code blocks", "feed: add an Atom feed"],
        24, 0, 0,
    ),
    "dotfiles": (
        "Shell and editor settings, kept in one place.",
        """# Current

- [ ] zsh: faster prompt

# Backlog

- [ ] git: sign the commits
- [ ] editor: spell check in Markdown
""",
        [],
        12, 1, 0,
    ),
    "garden": (
        "A planting calendar and notes for the vegetable patch.",
        """# Current

- [-] beds: plan the spring rotation
- [ ] seeds: order tomatoes and beans

# Backlog

- [ ] compost: second bin
""",
        [],
        0, 0, 0,
    ),
    "recipes": ("Family recipes, one Markdown file each.", None, [], 8, 0, 0),
    "weather-cli": (
        "A command-line weather forecast.",
        """# Current

- [b] api: the provider changed its keys
- [ ] cli: --units metric|imperial
- [ ] cli: a week view

# Backlog

- [ ] cache: keep the last forecast for an hour
- [ ] docs: a screenshot in the README
""",
        [],
        18, 0, 0,
    ),
}


def git(repo, *args, when=None):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    if when is not None:
        stamp = f"@{int(when)} +0000"
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    config = ["-c", "user.name=Demo", "-c", "user.email=demo@example.com", "-c", "init.defaultBranch=main",
              "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *config, *args], cwd=repo, env=env, check=True, capture_output=True)


def commit_days(count, rng):
    """`count` commit times over the last 16 weeks, more of them lately, none after now."""
    times = sorted(NOW - rng.triangular(0, 112, 0) * DAY for _ in range(count))
    return [min(t, NOW - 3600) for t in times]


def make(projects, home):
    rng = random.Random(7)
    remotes = home / "remotes"
    for name, (purpose, todo, done, commits, dirty, ahead) in PROJECTS.items():
        path = projects / name
        path.mkdir(parents=True)
        (path / "CLAUDE.md").write_text(f"# {name}\n\n## Purpose\n\n{purpose}\n")
        if todo is not None:
            (path / "TODO.md").write_text(todo)
        if name == "weather-cli":
            (path / "todo.d").mkdir()
            (path / "todo.d" / "inbox-1.md").write_text("- [ ] cli: colour the rain chance\n")
        if not commits:  # no git: Claude Code sessions are its only activity
            logs = home / ".claude" / "projects" / "".join(c if c.isalnum() else "-" for c in str(path))
            logs.mkdir(parents=True)
            times = commit_days(10, rng)
            for i, when in enumerate(times):
                log = logs / f"session-{i}.jsonl"
                log.write_text("{}\n")
                os.utime(log, (when, when))
            if todo is not None:
                os.utime(path / "TODO.md", (times[-1], times[-1]))
            continue
        git(path, "init", "-q")
        times = commit_days(commits, rng)
        before_monday = MONDAY.timestamp() - 2 * DAY
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "Start", when=min(times[0], before_monday))
        for i, when in enumerate(times[1:], 1):
            with open(path / "notes.md", "a") as notes:
                notes.write(f"- note {i}\n")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", f"Update the notes ({i})", when=when)
        if todo is not None and done:
            text = (path / "TODO.md").read_text()
            for task in done:
                text = text.replace(f"- [ ] {task}", f"- [x] {task}")
            (path / "TODO.md").write_text(text)
            git(path, "commit", "-q", "-am", "Finish tasks", when=NOW - 2 * 3600)
        remote = remotes / f"{name}.git"
        remote.parent.mkdir(exist_ok=True)
        git(path.parent, "init", "-q", "--bare", str(remote))
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "-u", "origin", "main")
        for i in range(ahead):
            with open(path / "notes.md", "a") as notes:
                notes.write(f"- unpushed {i}\n")
            git(path, "commit", "-q", "-am", f"Unpushed note {i}", when=NOW - (ahead - i) * 1800)
        for i in range(dirty):
            (path / f"draft-{i}.md").write_text("draft\n")
        if todo is not None:  # LAST is the newest commit or TODO.md's mtime: date the list back to its last commit
            last = NOW - ahead * 1800 if ahead else (NOW - 2 * 3600 if done else times[-1])
            os.utime(path / "TODO.md", (last, last))


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    home = Path(sys.argv[1]).absolute()  # not resolved: the picker keys sessions by HOME as given, /tmp and not /private/tmp
    if home.exists() and any(home.iterdir()) and not (home / MARKER).exists():
        sys.exit(f"refusing to delete {home}: it is not empty and this script did not make it")
    shutil.rmtree(home, ignore_errors=True)
    projects = home / "Documents" / "Projects"
    projects.mkdir(parents=True)
    (home / MARKER).touch()
    make(projects, home)


if __name__ == "__main__":
    main()
