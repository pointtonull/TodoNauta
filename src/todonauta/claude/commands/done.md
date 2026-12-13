---
description: Mark this session's task done and close the session
argument-hint: [!] [optional note]
allowed-tools: Bash(todonauta todo:*), Bash(todonauta close:*)
disable-model-invocation: true
---

The user typed `/done`: finish this session's task and close the session. Typed after it: $ARGUMENTS

Run `tn` by its long name, `todonauta`, as written below and wherever what it prints names it: another command called `tn` may come first on the PATH.

1. **Find the task(s).** The `[-]` task(s) this session was started on (named in the prompt that began it; `todonauta todo up-next` lists the ones in progress). Never touch another session's `[-]`. No project `TODO.md`, or no task of its own: skip steps 2 and 3 and go to 4.
2. **Verify first.** `/done` is the go to close, not the proof. Run what proves the work (tests, the command's output) unless this session already showed it, and say how in the reply. Work that is visibly unfinished, or a check that fails: do not mark, do not close; reply with what is missing, and stop. A task with nothing to run (a question, a decision): the user's `/done` is the confirmation, and say so. **`/done !` skips this step**, like vim's `:wq!`: when what they typed after `/done` (above) starts with `!`, or with `\!` (the form Claude Code may hand the `!` over in), the user vouches for the work. Run no check and do not second-guess it; their tasks count as verified in step 3, and the reply says the `[x]` rests on their word and nothing was run. The `!` skips only this step: a list that asks for a review (`todonauta todo done` exits 1 and prints a brief) still gets it.
3. **Mark it.** `todonauta todo done "<unique piece of its text>"` for each verified task, by text, never by number. Follow what it prints (the review brief when the list wants one, then the comb of the list, kept short). A task the session holds that is not verified stays `[-]`; closing makes it `[b]`, which is right.
4. **Decide whether to close.** Close only when nothing waits on the user: a reply that asks them to decide something or to take a step themselves does not close.
5. **Close**, only then: as the very last tool call, run `todonauta close`. It returns at once and closes the session a few seconds after this turn ends, so the reply still renders and the Stop hooks run. Then write the reply and make no other tool call. If it refuses (exit 2), say so in the reply: the session stays open. Without the close (something waits on the user, or no task), just write the reply.
