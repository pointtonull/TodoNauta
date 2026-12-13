---
description: Mark this session's task won't do ([w]) and close the session
argument-hint: [why not]
allowed-tools: Read, Edit, Bash(todonauta todo:*), Bash(todonauta close:*)
disable-model-invocation: true
---

The user typed `/drop`: they decided against this session's task, so mark it `[w]` (won't do) and close the session. $ARGUMENTS

Run `tn` by its long name, `todonauta`, as written below and wherever what it prints names it: another command called `tn` may come first on the PATH.

1. **Find the task(s).** The `[-]` task(s) this session was started on (named in the prompt that began it; `todonauta todo up-next` lists the ones in progress). Never touch another session's `[-]`. No project `TODO.md` or no task of its own: nothing to mark; say so in the reply and do not close.
2. **Mark it `[w]` by hand.** Only the user decides that a task won't be done, and typing `/drop` is that decision, for this session's own task(s) and no other. Read `TODO.md`, then one Edit per task that changes only its status mark: `- [-] <text>` becomes `- [w] <text>`, the text byte for byte, the line where it is (no move, no `todonauta todo fmt`). No `todonauta todo` verb writes `[w]`: do **not** run `todonauta todo drop`, which writes `[f]` (no longer makes sense), not the user's "won't do". No `todonauta todo done` or `todonauta todo moved` either, no checks, no new work: the user wants out.
3. **Say why**, in the reply only: the words after `/drop` are the reason; with none, leave it out. `TODO.md` holds no notes, and the task's text is not reworded.
4. **Close**, only once every mark took: as the very last tool call, run `todonauta close`. It returns at once and closes the session a few seconds after this turn ends, so the reply still renders and the Stop hooks run. The plugin's hook leaves a `[w]` task alone when the session closes; any other task the session holds and left `[-]` becomes `[b]`. Then write the reply, naming each task marked `[w]`, and make no other tool call. If an Edit failed (the line was not found or not unique), do not close: closing would leave the task `[b]`, not `[w]`; reply with what went wrong. If `todonauta close` refuses (exit 2), say so: the task is `[w]` and the session stays open.
