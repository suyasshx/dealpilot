"""dealpilot status: is everything running, what does it cost, and how good is it?

One screen, read from PostgreSQL. The exit code is 1 if something needs a person, so a
scheduled task can raise an alarm; 2 if the database can't be reached.
"""

import asyncio
from typing import Annotated

import typer
from sqlalchemy.exc import SQLAlchemyError

from dealpilot.cli.db import cli_session
from dealpilot.ops.show import Table, backlogs, jobs_in_trouble, remarks, tables
from dealpilot.ops.status import Status, alarms, load_status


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
    for job, kind, state, age, error in jobs_in_trouble(s):
        lines.append(f"  {job} {kind:21} {state:7} {age:>7}  {error}")
    lines += ["", *(f"{name:23} {value}" for name, value in backlogs(s))]
    lines += ["", f"LAST {s.days} DAYS", ""]
    for table in tables(s):
        lines += _text(table)
    return "\n".join([*lines, *remarks(s)])


def _text(table: Table) -> list[str]:
    if not table.rows:
        return [f"{table.header[0]}: none", ""]
    both = (table.header, *table.rows)
    widths = [max(len(row[i]) for row in both) for i in range(len(table.header))]
    lines = [
        "  ".join(
            f"{cell:{a}{w}}" for cell, a, w in zip(row, table.align, widths, strict=True)
        ).rstrip()
        for row in both
    ]
    return [*lines, ""]
