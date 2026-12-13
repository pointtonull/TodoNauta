"""`tn stats`: how long Claude Code sessions run, read from Claude Code's own transcripts (ADR-039).

Two pure steps, so each is tested on small synthetic transcripts: `read_session` turns one `<id>.jsonl` into a `Record`,
`report` turns the records into text tables. The definitions are the ADR's:

- A typed prompt is a user line that is not a tool result, not meta, not a compaction summary and not hook text (it
  does not start with `<`). A turn is a distinct assistant message id on the main chain (a message spans several lines).
- A compaction is a `compact_boundary` line. Active minutes add the gaps between the lines of a session that are 10
  minutes or less, since tabs stay open overnight.
- The context of a turn is the input side of its usage: input, cache read and cache creation tokens.
- A hand-over is a session whose first typed prompt starts `PROMPT_START`, the words `,mta` and `tn todo claude` use.
  Every other interactive session is free-form. Interactive means the transcript's `entrypoint` is `cli`; a
  `claude -p` run (`sdk-cli`: hooks, reviewers, scripts) is no session of the user's and is left out.
- `s.todo start`, `done` and `add` are counted from the Bash calls (`tn todo` and `todonauta todo` too), so a mention
  inside a quoted string or a commit message is not one.

Sessions whose first line is a compaction summary are continuations, not starts, and are left out. A resumed session
(`claude --resume`) is a transcript of its own that repeats the lines before it, so it counts again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from math import ceil
from pathlib import Path
from statistics import median

from todonauta.todo import PROMPT_START

GAP_MINUTES = 10  # a longer silence between two lines is a tab left open, not work
LINES = ('"user"', '"assistant"', '"compact_boundary"')  # a line without one is a blob or bookkeeping: not parsed (spacing-proof)
TODO_VERB = re.compile(
    r"(?:^|[;&|(])[ \t]*(?:\w+=\S*[ \t]+)*(?:s\.todo|tn todo|todonauta todo)[ \t]+(start|done|add)\b", re.MULTILINE
)
TASK_LINE = re.compile(r"- \[.\] (.*)")
LENGTH_BUCKETS = ((30, 60), (60, 100), (100, None))  # turns, for the compaction table; shorter sessions rarely compact
MIN_TURNS_FOR_GROWTH = 10


@dataclass
class Record:
    path: str
    started: datetime | None = None  # first timestamp, local time
    interactive: bool = False
    continued: bool = False  # the first user line is a compaction summary
    first_prompt: str = ""
    prompts: int = 0
    turns: int = 0
    active_minutes: float = 0.0
    compactions: int = 0
    compact_points: list = field(default_factory=list)  # tokens in the context when each compaction fired
    model: str = ""  # the one with most turns
    start_context: int | None = None
    end_context: int | None = None
    todo_verbs: Counter = field(default_factory=Counter)
    turns_after_done: int | None = None  # turns after the first `done`; None when the session never ran it
    prompt_after_done: bool = False

    @property
    def handover(self) -> bool:
        return self.first_prompt.startswith(PROMPT_START)


def typed_text(line: dict) -> str | None:
    """The text the user typed on a user line, or None when the line is something else."""
    if line.get("isMeta") or line.get("isCompactSummary") or line.get("isSidechain"):
        return None
    content = (line.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip() or content.startswith("<"):
        return None
    return content


def context_of(usage: dict) -> int:
    return sum(usage.get(key) or 0 for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def read_session(path) -> Record:
    """One transcript as a Record. Unreadable lines are skipped; a file with no readable line is an empty Record."""
    record = Record(path=str(path))
    seen = set()  # assistant message ids
    models = Counter()
    stamps = []
    first_user = True
    done_seen = False
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            if not any(mark in raw for mark in LINES):
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if line.get("entrypoint") == "cli":
                record.interactive = True
            if line.get("isSidechain"):
                continue
            kind = line.get("type")
            if kind == "system" and line.get("subtype") == "compact_boundary":
                record.compactions += 1
                points = (line.get("compactMetadata") or {}).get("preTokens")
                if points:
                    record.compact_points.append(points)
                continue
            if kind not in ("user", "assistant"):
                continue
            stamp = parse_time(line.get("timestamp"))
            if stamp:
                stamps.append(stamp)
            if kind == "user":
                if first_user:
                    first_user = False
                    record.continued = bool(line.get("isCompactSummary"))
                text = typed_text(line)
                if text is not None:
                    record.prompts += 1
                    record.first_prompt = record.first_prompt or text
                    record.prompt_after_done = record.prompt_after_done or done_seen
                continue
            message = line.get("message") or {}
            ident = message.get("id")
            if not ident or message.get("model") == "<synthetic>":
                continue
            if ident not in seen:
                seen.add(ident)
                models[message.get("model") or ""] += 1
                context = context_of(message.get("usage") or {})
                if context:
                    record.start_context = record.start_context or context
                    record.end_context = context
                if done_seen:
                    record.turns_after_done = (record.turns_after_done or 0) + 1
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash":
                    for verb in TODO_VERB.findall((block.get("input") or {}).get("command") or ""):
                        record.todo_verbs[verb] += 1
                        if verb == "done" and not done_seen:
                            done_seen = True
                            record.turns_after_done = 0
    record.turns = len(seen)
    record.model = models.most_common(1)[0][0] if models else ""
    record.started = stamps[0].astimezone() if stamps else None
    record.active_minutes = sum(gap for gap in gaps(stamps) if gap <= GAP_MINUTES)
    return record


def parse_time(text) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def gaps(stamps):
    return [(later - earlier).total_seconds() / 60 for earlier, later in zip(stamps, stamps[1:])]


def projects_dir(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def read_all(root) -> list:
    """Every `<project>/<id>.jsonl` under root (the sub-agents' folders are not read)."""
    return [read_session(path) for path in sorted(Path(root).glob("*/*.jsonl"))]


def select(records, since=None, until=None, model=None):
    """The sessions to report on and how many each rule left out: (kept, {reason: count})."""
    kept, left_out = [], Counter()
    for record in records:
        if not record.interactive:
            left_out["not interactive (claude -p)"] += 1
        elif record.continued:
            left_out["continuation of another session"] += 1
        elif not record.first_prompt:
            left_out["no typed prompt"] += 1
        elif record.started is None or (since and record.started.date() < since) or (until and record.started.date() > until):
            left_out["outside the dates"] += 1
        elif model and model not in record.model:
            left_out["other model"] += 1
        else:
            kept.append(record)
    return kept, left_out


def percentile(values, pct):
    """Nearest rank: the smallest value with at least pct percent of the values at or below it."""
    ordered = sorted(values)
    return ordered[max(ceil(pct / 100 * len(ordered)) - 1, 0)] if ordered else None


def pct_over(records, key, limit) -> str:
    return f"{100 * sum(1 for r in records if key(r) > limit) / len(records):.0f}%" if records else "-"


def spread(values, pcts, scale=1) -> str:
    cells = [percentile(values, p) for p in pcts]
    return " / ".join("-" if c is None else f"{c / scale:.0f}" for c in cells)


def fmt_tokens(value) -> str:
    return "-" if value is None else f"{value / 1000:.0f}k"


def table(rows, header=None) -> str:
    """Left-aligned first column, right-aligned others, two spaces apart."""
    rows = ([header] if header else []) + rows
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.ljust(w) if i == 0 else cell.rjust(w) for i, (cell, w) in enumerate(zip(row, widths))).rstrip()
        for row in rows
    )


def groups_of(records) -> dict:
    return {"free-form": [r for r in records if not r.handover], "hand-over": [r for r in records if r.handover]}


def length_section(groups) -> str:
    def row(label, make):
        return [label, *(make(rs) for rs in groups.values())]

    rows = [
        row("sessions", lambda rs: str(len(rs))),
        row("typed prompts, p50 / p90", lambda rs: spread([r.prompts for r in rs], (50, 90))),
        row("sessions over 10 prompts", lambda rs: pct_over(rs, lambda r: r.prompts, 10)),
        row("turns, p50 / p90 / max", lambda rs: spread([r.turns for r in rs], (50, 90, 100))),
        row("sessions over 150 turns", lambda rs: pct_over(rs, lambda r: r.turns, 150)),
        row("sessions over 300 turns", lambda rs: pct_over(rs, lambda r: r.turns, 300)),
        row("active minutes, p50 / p90", lambda rs: spread([r.active_minutes for r in rs], (50, 90))),
        row("sessions over 60 active minutes", lambda rs: pct_over(rs, lambda r: r.active_minutes, 60)),
    ]
    return table(rows, ["", *groups])


def month_section(records) -> str:
    months = sorted({r.started.strftime("%Y-%m") for r in records})
    rows = []
    for month in months:
        for name, rs in groups_of([r for r in records if r.started.strftime("%Y-%m") == month]).items():
            if rs:
                rows.append([month, name, str(len(rs)), spread([r.prompts for r in rs], (90,)), pct_over(rs, lambda r: r.prompts, 10)])
    return table(rows, ["month", "kind", "sessions", "prompts p90", "over 10 prompts"])


def handover_section(handovers) -> str:
    if not handovers:
        return "no hand-overs"
    n = len(handovers)

    def ran(verb):
        return sum(1 for r in handovers if r.todo_verbs[verb])

    done =[r for r in handovers if r.turns_after_done is not None]
    prompts = Counter(r.first_prompt for r in handovers)
    after = [r.turns_after_done for r in done]
    share = [100 * r.turns_after_done / r.turns for r in done if r.turns]
    rows = [
        ["ran `add` at least once (side work parked)", f"{ran('add')} of {n}"],
        ["ran `start` (took a second task)", f"{ran('start')} of {n}"],
        ["ran `done`", f"{len(done)} of {n}"],
        ["closed without `done`", f"{n - len(done)} of {n}"],
        ["turns after the first `done`, p50", "-" if not after else f"{median(after):.0f}"],
        ["... as a share of the session, p50", "-" if not share else f"{median(share):.0f}%"],
        ["typed another prompt after `done`", f"{sum(1 for r in done if r.prompt_after_done)} of {len(done)}"],
        ["distinct hand-over prompts", str(len(prompts))],
        ["... handed over more than once", str(sum(1 for c in prompts.values() if c > 1))],
    ]
    return table(rows)


def context_section(groups) -> str:
    def row(label, make):
        return [label, *(make(rs) for rs in groups.values())]

    def growth(rs):
        values = [
            (r.end_context - r.start_context) / (r.turns - 1)
            for r in rs
            if not r.compactions and r.turns >= MIN_TURNS_FOR_GROWTH and r.start_context and r.end_context
        ]
        return "-" if not values else f"{median(values) / 1000:.1f}k"

    def compacted(rs, low, high):
        inside = [r for r in rs if low <= r.turns and (high is None or r.turns < high)]
        return f"{sum(1 for r in inside if r.compactions)} of {len(inside)}"

    def fmt_spread(values, pcts):
        cells = [percentile(values, p) for p in pcts]
        return " / ".join(fmt_tokens(c) for c in cells)

    rows = [
        row("context at turn 1, p10 / p50 / p90", lambda rs: fmt_spread([r.start_context for r in rs if r.start_context], (10, 50, 90))),
        row("compaction point, p10 / p50 / p90", lambda rs: fmt_spread([p for r in rs for p in r.compact_points], (10, 50, 90))),
        row("sessions that compacted", lambda rs: f"{sum(1 for r in rs if r.compactions)} of {len(rs)}"),
        *[
            row(f"... with {low}-{high} turns" if high else f"... with {low}+ turns", lambda rs, low=low, high=high: compacted(rs, low, high))
            for low, high in LENGTH_BUCKETS
        ],
        row("added/turn, never compacted, p50", growth),
    ]
    return table(rows, ["", *groups])


def longest_section(handovers, count=3) -> str:
    rows = []
    for r in sorted(handovers, key=lambda r: r.turns, reverse=True)[:count]:
        task = TASK_LINE.search(r.first_prompt)
        rows.append([f"{r.started:%Y-%m-%d}", str(r.turns), str(r.prompts), str(r.compactions), (task.group(1) if task else "")[:40]])
    return table(rows, ["started", "turns", "prompts", "compactions", "task"]) if rows else "no hand-overs"


def report(records, left_out=None, since=None, until=None, model=None) -> str:
    groups = groups_of(records)
    window = {(True, True): f"{since} to {until}", (True, False): f"since {since}", (False, True): f"until {until}"}.get(
        (bool(since), bool(until)), "all dates"
    )
    scope = f"{len(records)} sessions, {window}" + (f", model {model}" if model else "")
    skipped = "; ".join(f"{n} {why}" for why, n in sorted((left_out or {}).items()))
    parts = [
        f"tn stats: how long sessions run ({scope})",
        "Length\n" + length_section(groups),
        "By month\n" + month_section(records) if records else "",
        "Hand-over rules\n" + handover_section(groups["hand-over"]),
        "Context\n" + context_section(groups),
        "Longest hand-overs\n" + longest_section(groups["hand-over"]),
        f"Left out: {skipped}" if skipped else "",
    ]
    return "\n\n".join(p for p in parts if p) + "\n"


DESCRIPTION = """\
Report how long your Claude Code sessions run, from the transcripts Claude
Code keeps under ~/.claude/projects. Sessions are split in two: hand-overs,
which start from a TODO.md task (`tn todo claude`, the editor keys), and
free-form ones. For each: prompts you typed, turns, active minutes, how often
the context was compacted, and what a hand-over did with `tn todo start`,
`add` and `done`.

A turn is one assistant message. Active minutes skip silences over 10, since
tabs stay open overnight. `claude -p` runs are not counted. Transcripts
Claude Code has deleted are not either, so an early window may hold few
sessions: the first lines say how many.
"""


def parse_day(text) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date: use YYYY-MM-DD") from None


def build_parser():
    parser = argparse.ArgumentParser(prog="tn stats", description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", type=parse_day, metavar="DATE", help="only sessions started on or after DATE (YYYY-MM-DD)")
    parser.add_argument("--until", type=parse_day, metavar="DATE", help="only sessions started on or before DATE")
    parser.add_argument("--model", metavar="TEXT", help="only sessions whose main model contains TEXT, e.g. sonnet-5-5")
    parser.add_argument("--dir", type=Path, metavar="PATH", help="the transcripts folder (default: ~/.claude/projects)")
    return parser


def main(argv=None, env=None, out=None) -> int:
    args = build_parser().parse_args(argv)
    out = sys.stdout if out is None else out
    root = args.dir or projects_dir(env)
    if not root.is_dir():
        print(f"tn stats: no transcripts folder at {root}", file=sys.stderr)
        return 1
    records = read_all(root)
    kept, left_out = select(records, args.since, args.until, args.model)
    if not kept:
        print(f"tn stats: no session to report on among {len(records)} transcripts under {root}", file=sys.stderr)
        return 1
    out.write(report(kept, left_out, args.since, args.until, args.model))
    return 0
