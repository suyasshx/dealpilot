"""dealpilot status: is everything running, what does it cost, and how good is it?

One screen, read from PostgreSQL. The exit code is 1 if something needs a person, so a
scheduled task can raise an alarm; 2 if the database can't be reached.
"""

import asyncio
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from typing import Annotated

import typer
from sqlalchemy.exc import SQLAlchemyError

from dealpilot.cli.db import cli_session
from dealpilot.ops.status import Backlog, Status, alarms, load_status

OUTCOMES = {
    "unasked": "filled unasked",
    "approve": "approved",
    "edit": "edited",
    "reject": "rejected",
    "pending": "waiting",
    "conflict": "conflict",
    "superseded": "replaced",
}


def status(
    days: Annotated[int, typer.Option(min=1, help="How many days the numbers go back.")] = 7,
) -> None:
    """Show what is stuck, what the model costs, and what people rejected."""

    async def load() -> Status:
        async with cli_session() as session:
            return await load_status(session, days=days)

    try:
        current = asyncio.run(load())
    except (OSError, SQLAlchemyError) as exc:
        typer.echo(f"can't read the database: {exc}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(render(current))
    raise typer.Exit(code=1 if alarms(current) else 0)


def render(s: Status) -> str:
    needs = alarms(s)
    lines = ["NEEDS ATTENTION", *(f"  {a}" for a in needs)] if needs else ["Nothing is stuck."]
    for job in s.jobs_in_trouble:
        error = (job.error or "no error yet").splitlines()[0][:90]
        lines.append(f"  {job.id[:8]} {job.kind:21} {job.status:7} {_age(job.age):>7}  {error}")
    lines += [
        "",
        f"Open jobs               {_backlog(s.jobs)}",
        f"Changes for HubSpot     {_backlog(s.outbox)}",
        f"Proposals to decide     {_backlog(s.proposals)}",
        "",
        f"LAST {s.days} DAYS",
        "",
    ]
    lines += _table(
        "<<>>>>>",
        ["model calls", "", "calls", "cost", "median", "p95", "cut off"],
        [
            [m.purpose, m.model, str(m.calls), f"${m.cost_usd:.4f}",
             _seconds(m.median_ms), _seconds(m.p95_ms), str(m.cut_off)]
            for m in s.models
        ],
    )  # fmt: skip
    lines += _table(
        "<>>>><",
        ["extractions", "runs", "failed", "facts kept", "dropped", "why"],
        [
            [name, str(q.runs), str(q.failed), str(q.kept),
             _share(q.dropped.total(), q.kept + q.dropped.total()),
             ", ".join(f"{n} {reason}" for reason, n in q.dropped.most_common())]
            for name, q in s.extractions.items()
        ],
    )  # fmt: skip
    total = sum(s.decisions.values(), Counter[str]())
    rows = [*sorted(s.decisions.items()), ("total", total)] if s.decisions else []
    lines += _table(
        "<" + ">" * len(OUTCOMES),
        ["proposals made", *OUTCOMES.values()],
        [[name, *(str(counts[o]) for o in OUTCOMES)] for name, counts in rows],
    )
    if decided := total["approve"] + total["edit"] + total["reject"]:
        rejected = _share(total["reject"], decided)
        lines.append(f"People rejected {rejected} of the {decided} proposals they decided.")
    lines.append(
        f"Approved in these {s.days} days, but not written, because someone had changed the "
        f"field in HubSpot: {s.crm_conflicts}"
    )
    return "\n".join(lines)


def _backlog(b: Backlog) -> str:
    return f"{b.open}, the oldest for {_age(b.oldest)}" if b.oldest else str(b.open)


def _age(span: timedelta) -> str:
    minutes = int(span.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h {minutes % 60}m" if hours < 24 else f"{hours // 24}d {hours % 24}h"


def _seconds(ms: float) -> str:
    return (
        f"{ms / 1000:.1f}s" if ms < 60_000 else f"{int(ms // 60_000)}m {int(ms % 60_000 / 1000)}s"
    )


def _share(part: int, whole: int) -> str:
    return f"{part} ({100 * part / whole:.0f}%)" if whole else str(part)


def _table(align: str, header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """align: "<" (left) or ">" (right) for each column."""
    if not rows:
        return [f"{header[0]}: none", ""]
    widths = [max(len(row[i]) for row in (header, *rows)) for i in range(len(header))]
    lines = [
        "  ".join(f"{cell:{a}{w}}" for cell, a, w in zip(row, align, widths, strict=True)).rstrip()
        for row in (header, *rows)
    ]
    return [*lines, ""]
