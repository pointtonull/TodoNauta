# ❄️ TodoNauta

> Don't panic. Take the impossible one small win at a time.

TodoNauta (`tn`) is a terminal project picker and a `TODO.md` task list that
you and your Claude Code sessions work from together. Each session takes one
task, the list holds where everything stands, and you decide what comes next.
The name nods to *El Eternauta*, the comic by Héctor G. Oesterheld and
Francisco Solano López; the ❄️ is its deadly snowfall.

![tn's picker: each project's tasks, activity and git state; the arrow keys
re-sort it, typing filters it, and Enter opens the project's
TODO.md](docs/demo/picker.gif)

## The workflow

1. **Pick a project.** `tn` opens a picker over the folders in your projects
   folder (see Settings), with each one's open tasks, the tasks done this week
   and its git state. Enter opens the project's `TODO.md` in `$EDITOR`, and the
   shell function (see Install) leaves your shell in the project's folder.
   `tn ls` prints the same projects as a table and `tn new` makes one.
2. **Write the task down.** `tn todo add "api: rate limits"` adds it to
   `# Backlog`, or to `# Current` with `--current`. One idea per line, at most
   200 characters: `add` refuses a longer one. It also refuses a task an open
   one already covers. To tell, it asks Claude Haiku through `claude -p`, which
   sends the open tasks to Anthropic; `PTODO_SIMILAR=off` asks no model.
3. **Hand it to a session.** `tn todo claude "rate limits"` marks the task
   `[-]` and starts Claude Code on it in the list's folder. That session owns
   the task; a task that already has a session gets that session back.
4. **Finish it.** The session works on its own task and runs
   `tn todo done "rate limits"` only once the work is verified, then combs the
   rest of the list (step 6 of Planning the list). In the session,
   `/todonauta:done` does the same and then closes the session.
5. **See where things stand.** Bare, `tn todo` prints the head of the list: the
   tasks in progress, the blocked ones and the next open ones.

## One list, several sessions

No one survives alone. You and your Claude Code sessions work from the same
`TODO.md`, and the mark on each line says where its task stands:

```markdown
# Current

- [-] api: pagination: add cursors to the list endpoint
- [-] docs: install: say which Python it needs
- [b] ci: cache the dependencies
- [ ] api: rate limits

# Backlog

- [ ] api: errors: one shape for every response
- [ ] web: dark mode
```

### `[-]`: in progress, one task per session

Several tasks can be in progress at once, each with its own session.
`tn todo start "rate limits"` marks a task `[-]` and moves it to the top of
`# Current`. It leaves the other `[-]` tasks alone (`--only` puts them back to
`[ ]`). With more than one in progress, name the one you finish:
`tn todo done "rate limits"`.

Nothing stops a session from changing another session's task. Tell your agents
to work on their own and leave the rest as they are.

### `[b]`: blocked, the session closed first

With the Claude Code plugin installed (see Install), closing a session while a
task it owns is still `[-]` marks that task `[b]`. A session owns the tasks its
first prompt handed to it (one that begins `Work on this task from TODO.md` and
quotes their `- [-]` lines), or the one it started with `tn todo start`. When it
starts another task it moves on: only the new one is its own, and the ones it
left stay `[-]` when it closes. A task the hook only guessed at is never
blocked. `/clear` blocks nothing, since the new session takes the task over, and
a task that another running session also holds stays `[-]`.

Resuming the session puts its task back to `[-]`. Any other session takes it up
by its text, because a `[b]` task has no number: `tn todo start "cache"`.

### `[m]`: moved, handed to someone else

To hand a task to another project's list, add it there, then leave a stub here:

```sh
(cd ../web && tn todo add --inbox "dark mode")
tn todo moved "dark mode" --to web
```

The line becomes `- [m] web: dark mode`: finished with here, but neither done
nor dropped, and no longer counted as open. Use it too for a task that
duplicates another. `moved` only marks the line, so it sends nothing anywhere,
and `--to` is printed, never written to the file. (`tn todo delegate`, which
moves the tasks whose first label names another project, leaves no stub.)

### No lock: add from outside through the inbox

`TODO.md` has no lock: each command reads the file, changes it and writes it
back whole. Two commands that write at the same instant can lose a change
without saying so, or one of them can fail, so look at the list again after a
burst of them.

A script, or a session working in another project, should add with
`tn todo add --inbox`. It leaves `TODO.md` alone and puts the task in a new file
under `todo.d/` beside it, which the next command that changes the list merges
in. Until then, `tn todo head` says how many are waiting.

### A review before `[x]`

The session that did the work is the one least likely to doubt it. A list can
ask for a second opinion. It is off by default; turn it on in the front matter,
at the top of `TODO.md`:

```yaml
---
review: adversarial
---
```

Now `tn todo done`, run by a Claude Code session, marks nothing. It exits 1 and
prints a brief for a fresh reviewer, whose job is to show that the task is not
done. The session starts that reviewer as a new subagent, with the brief and
the paths the work touched, and without its own conclusion: a reviewer that is
handed the conclusion confirms it.

- `VERDICT: BROKEN - ...`: the task stays `[-]`. Fix what was found and ask a
  new reviewer.
- `VERDICT: HOLDS - ...`: the session runs
  `tn todo done --reviewed 'VERDICT: HOLDS - ...' "<the task's full text>"`,
  which marks it `[x]`. The verdict is printed, not written to the list.

Only `done` is held back, and your own shell and editor never are (a `!` command
typed inside Claude Code counts as the session's).

On its own, `--reviewed` is the session's word that a review ran. The plugin
(see Install) adds a check: `tn review-gate`, a Claude Code `PreToolUse` hook
that denies the command unless the transcript shows a reviewer built from the
brief whose latest verdict on that task is `HOLDS`. It stops casual
self-certification. It is not a sandbox: a session that sets out to get around
it can. `REVIEW_GATE=off` switches it off.

The plugin checks `Bash` and `Monitor` calls. A tool of your own that runs
commands (an MCP tool, say) is checked too once `config.toml` names it,
`review_tools = ["<the tool's name>"]`, and a `PreToolUse` hook in Claude Code's
`settings.json` has that name as its matcher and `todonauta review-gate` as its
command. `tn review-gate --help` says how the command is read.

## Planning the list

There is no planner to install: the planning pass is made of verbs the tools
already have. In the order they come:

1. **Capture.** A script, or a session in another project, adds with
   `tn todo add --inbox`. The task waits in `todo.d/` and `TODO.md` is not
   touched.
2. **Tidy.** `tn todo import` merges `todo.d/` into the list,
   `tn todo delegate` hands the tasks whose first label names another project to
   that project's inbox, `tn todo archive` moves the finished tasks under a
   dated section, `tn todo rotate` moves the dated sections older than 30 days
   into `todo.archive/<year>.md`, and `tn todo fmt` groups each section (in
   progress, blocked, open, finished). None of them rewords a task. In Neovim
   the key `,mtt` runs these together and then the sort (step 5); it is in the
   package's Neovim plugin (see Neovim keys), and the verbs work without it.
3. **Reword.** `,mtr`, on a task or a selection in Neovim, asks a model to word
   the open tasks by the list's rules (`task: subtask`, one idea, at most 200
   characters). It is the one step that rewords, and only the tasks you point
   at: `[-]` and `[b]` tasks pass through untouched, because a session is tied
   to its task by the exact text. It changes the buffer, not the file, so `u`
   undoes it and you save when you are happy, and the text of those tasks goes
   to Claude. The key stays outside the package: it calls a tool of its
   author's that TodoNauta does not ship, and no `tn` verb does this step.
4. **Explore.** A task whose text ends in a lone `+` after a space
   (`docs: SQL window functions +`) is not done: `tn todo start` tells the
   session to explore it, `tn todo add` each thing it finds as a task of its
   own, and then `tn todo done` the exploratory one. `Gen3+` and `C++` are not
   marks. Every `tn todo start` also asks whether the task is ready (one idea,
   small enough for one session, clear) and, if not, to split it, explore it or
   ask; the question is printed, never written to the list.
5. **Rank.** `tn todo sort` puts the open tasks in order by running the program
   that the `sorter` setting names (see Settings), which may ask you to compare
   them two at a time. The program is yours to bring: with none set, `sort`
   refuses and says how to set one.
6. **Comb.** After `tn todo done`, the session is reminded to look through the
   rest of the list: finish what the same work also finished (and say how),
   mark a duplicate `moved`, drop only what is clearly obsolete and say why.
   Another session's `[-]` and every `[b]` stay as they are, and when in doubt
   the session asks.

A list has no slot for an estimate, a goal or a note, so the pass cannot
record one. It only prepares the list; the order and the choice of what to work
on stay with you. A planner that reads the list and proposes a plan is not
built.

## Install

TodoNauta needs Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). The
picker needs [fzf](https://github.com/junegunn/fzf), and the sessions are
[Claude Code](https://claude.com/claude-code). The picker reads the
projects in `~/Documents/Projects` unless you name another folder (see
Settings).

```sh
uv tool install git+https://github.com/OWNER/todonauta
```

That puts two commands on your `PATH`: `tn` and `todonauta`, one program under
a short and a long name. For `tn fausti` and the picker's `-w split|window`,
which drive iTerm2, install it with the `iterm2` extra instead:

```sh
uv tool install 'todonauta[iterm2] @ git+https://github.com/OWNER/todonauta'
```

To have the picker leave your shell in the project it opens, add the shell
function to `~/.zshrc`:

```sh
eval "$(tn shell zsh)"
```

The same line gives Tab completion: the commands, the verbs of `tn todo`, and
the project names after `tn open`. Put it after `compinit` has run (after
oh-my-zsh is sourced, if you use it), or the completion is not registered.

Then add the Claude Code plugin. It gives each session the head of the list
when it starts and whenever the list changes, names the session after its task,
marks the task `[b]` when the session closes first, and adds three commands
that end the session's task and then close the session: `/todonauta:done`
(verified, `[x]`), `/todonauta:block` (it cannot go on now, `[b]`, and a task that unblocks it goes on the list) and
`/todonauta:drop` (you decided against it, `[w]`: won't do):

```sh
claude plugin marketplace add OWNER/todonauta
claude plugin install todonauta@todonauta
```

The plugin's hooks run `todonauta todo hook` (and `todonauta review-gate`, see
"A review before `[x]`"), so install the package first: with no `todonauta` on
your `PATH`, they do nothing.

If you registered `tn todo hook` or `tn review-gate` in Claude Code's
`settings.json` yourself, take those entries out: with the plugin as well, every
hook would run twice.

Upgrade with `uv tool upgrade todonauta`, and remove it with
`uv tool uninstall todonauta`.

### Neovim keys

The package carries a small Neovim plugin: keys that mark the task under the
cursor, move it and add a task next to it (`,mtx` closes one), and `,mtt` tidies
the whole list. It is tested on Neovim 0.11 and needs nothing
else. Only `,mtt` starts a process, `tn todo`; the other keys edit the buffer.
It lives in the package's `nvim/` folder, so put that folder on Neovim's
`runtimepath` and call `setup`. The folder's path depends on how you installed,
so ask the package for it:

```sh
"$(uv tool dir)/todonauta/bin/python" -c 'import todonauta, pathlib; print(pathlib.Path(todonauta.__file__).parent / "nvim")'
```

The path holds the Python version, so ask again if you reinstall with another.
Then, in `init.lua`, with that path:

```lua
vim.opt.runtimepath:append("<the path printed above>")
require("todonauta_keys").setup({ prefix = ",mt", toggle = "<Space><Space>" })
```

All the settings are optional; the two above are shown with their defaults:

- `prefix` starts every key (`,mt` above). Calling `setup` again with another
  prefix takes the first prefix's keys away.
- `toggle` is the key that toggles a task: on a `[x]` task it is the new key, on
  any other line the done key. `toggle = false` leaves it unmapped.
- `command` is what starts the verbs for `,mtt` (default `{ "tn", "todo" }`).
  Neovim must find `tn` on its `PATH`; if it cannot, or `tn` is another
  program's (see "When `tn` is already taken"), set
  `command = { "todonauta", "todo" }`.

The keys are buffer-local, in every Markdown buffer and not only in a
`TODO.md`. With the default prefix:

| Key | Does |
| --- | --- |
| `,mt-` | marks the task `[-]` and moves it to the top of its paragraph |
| `,mt<Space>` | marks it `[ ]` |
| `,mtx` | marks it `[x]` and sinks it below the open tasks |
| `,mtf` | marks it `[f]` (dropped) and sinks it |
| `,mtw` | marks it `[w]` (won't do) and sinks it |
| `,mtb` | marks it `[b]` (blocked) |
| `,mtX` | marks it `[x]` and sinks it, and leaves a new task in its place with the same labels and an empty headline, the cursor on it |
| `,mtd` | moves it to the end of the open tasks of `# Current`; in Visual mode, every task of the selection, in their order, as one change (one `u`) |
| `,mtk`, `,mtj` | moves it to the top, to the bottom of its paragraph |
| `,mtl` | moves it to the top of `# Backlog` |
| `,mtn`, `,mtN` | adds an empty task after, before it, and starts typing in it |
| `,mts`, `,mtS` | adds a task after, before it with the same labels: `api: errors: one shape` gives `api: errors: ` |
| `,mtu`, `,mtU` | adds a task after, before it with the labels one level up: `api: ` |
| `,mtc`, `,mtC` | adds a task after, before it one level down: `api: errors: one shape: ` |
| `,mtg` | gathers the `[ ]` tasks of its paragraph that hold the word under the cursor, where the first of them is |
| `,mtt` | tidies the list (see below) |

A task of `# Backlog` that you mark moves into `# Current` first, as
`tn todo start` and `tn todo add --current` place one. On a line that is not a
task, a mark makes it one.

A mark, or a task added with `,mtn`, `,mts`, `,mtu` or `,mtc` (or their
capitals), is written to the file at once. The move that comes with a mark, the
cut of an added task down to its labels, the new task of `,mtX` and `,mtg`
change the buffer only: write them as you write any edit. Until you do, the file
holds the copy of the task that `,mts`, `,mtu` or `,mtc` was made from. `,mtg`
needs two `[ ]` tasks with the word in its paragraph, and says so when it has
fewer.

`.` repeats a key when [vim-repeat](https://github.com/tpope/vim-repeat) is
installed; without it nothing repeats and nothing fails. Each key is also a
`<Plug>(todonauta-...)` mapping, which is what `.` replays.

In the form that `tn ask` opens, no key marks or adds a task: `,mtx` flips the
option under the cursor instead.

`,mtt` works on a file called `TODO.md` only. If a ranking of the list is
already running (one started from a terminal, say, which holds the list's lock),
it does nothing and names the process; `tn todo sort --check` asks the same. It
saves the buffer and runs
`tn todo` `import`, `delegate`, `archive`, `rotate` and `fmt` in the list's
folder (step 2 of Planning the list), drops a task that appears twice in
`# Current` or `# Backlog` (the first copy stays), reloads the buffer and says
what it did in one line. Keys and pastes made while it waited are thrown away.
Then, for each of `# Current` and `# Backlog` that has two `[ ]` tasks, it ranks
the section with `tn todo sort` in the background, so Neovim stays usable while
you compare tasks in the sorter's pane. With no `sorter` in `config.toml`,
nothing is ranked and the note says how to set one. Edits you make while it
ranks win: the ranked file is dropped, the buffer saved and the ranking run
again, its comparisons cached. What the sorter's `[e]` key edited (tasks dropped,
reworded or added) is merged into those edits, and the note counts it; where you
and `[e]` changed the same task, both versions stay and the note says to check.

These are the keys the package has: the marks, the moves, the keys that add a
task, `,mtg`, `,mtt` and the toggle. Other keys of the author's own setup stay
outside it, because each calls a tool of its author's that TodoNauta does not
ship, such as `,mtr` (step 3 of Planning the list) and the keys that open a
session in a new tab. From a terminal, `tn todo claude` starts a session on a
task.

### Settings

`tn` reads its settings from `~/.config/todonauta/config.toml`
(`$XDG_CONFIG_HOME/todonauta/config.toml` when that is set). With no file it
uses the defaults. A path is absolute or starts with `~/`:

```toml
# the folder whose sub-folders are your projects (default ~/Documents/Projects)
projects_dir = "~/code"
# your personal list, which `tn todo sweep --all` reads with the projects'
# lists (default Main/TODO.md in projects_dir)
personal_list = "~/code/Main/TODO.md"
# your rules for working the list: each session is told where they are
# (default: none, and sessions are told of none)
rules_file = "~/todo-rules.md"
# true: `tn new` also writes an .envrc with `export iterm_tab_color="R G B"`,
# a colour no other project's .envrc sets (default false). It does something
# only if your shell paints the iTerm2 tab from that variable, and direnv or
# autoenv ask before they run the new file.
new_tab_color = true
# the program that ranks tasks, for `tn todo sort` and the ranking that `,mtt`
# runs (default: none, and `sort` refuses and says how to set one).
# TodoNauta ships no sorter: it is a program of your own
sorter = "~/bin/my-sorter"
```

`tn todo sort` calls the sorter as

```sh
my-sorter -l tasks --limit SECONDS --top N --top-only --shards 4 -o OUT IN
```

where `IN` holds the open tasks of one section, a `- [ ] text` line each. The
sorter writes them to `OUT`, best first: the first `N` in order, the rest in
any order. It may ask you to compare tasks while it runs, and `tn todo sort`
waits for it. `tn todo add --sorted` calls `my-sorter --record FILE` to keep
the order of the tasks in `FILE`. `tn todo --help` has the details.

A file `tn` cannot read, or a key it does not know, stops it with the file's
name. A session still starts with the list's head: only the rules file goes
unnamed.

### When `tn` is already taken

If another program already has a `tn` in uv's bin directory (`~/.local/bin`
unless you changed it), the install stops:

```
error: Executable already exists: tn (use `--force` to overwrite)
```

It exits 2 and installs neither command, not even `todonauta`. There are three
ways out.

**You don't need the other `tn`.** Install with `--force`: it replaces the
other program's `tn` with TodoNauta's. Uninstalling TodoNauta later does not
bring the other one back.

**Both, with TodoNauta's `tn` first.** Install into a directory of its own,
then put that directory ahead of the other on your `PATH`:

```sh
UV_TOOL_BIN_DIR="$HOME/.local/todonauta/bin" uv tool install git+https://github.com/OWNER/todonauta
# and in ~/.zshrc:
export PATH="$HOME/.local/todonauta/bin:$PATH"
```

Set the same `UV_TOOL_BIN_DIR` on every `uv tool upgrade todonauta` and
`uv tool upgrade --all`. An upgrade without it moves both commands back to the
default directory, and a `tn` already there is replaced without a word. The
other program stays reachable by its full path.

**Both, with the other `tn` first.** Install into a directory of its own as
above, but put it after the other on your `PATH`, and type `todonauta`, or an
alias of your own (`alias t=todonauta`), wherever this README types `tn`. An
alias only covers what you type. The plugin's hooks call `todonauta`, so they
keep working, but these call `tn` by name and get the other program:

- the shell function, which is itself named `tn`: leave it out, and the picker
  no longer moves your shell into the project;
- the Neovim key `,mtt`, which runs `tn todo`: set `command` in `setup` (see
  Neovim keys) to `{ "todonauta", "todo" }`;
- `/todonauta:done`, `/todonauta:block` and `/todonauta:drop`, which run
  `tn todo` and `tn close`;
- `tn ask --setup`, which switches on a form for Claude's questions: it
  registers the `tn` it finds first on your `PATH`.
