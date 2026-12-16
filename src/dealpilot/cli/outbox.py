"""Inspect and repair the outbox: the changes owed to HubSpot.

dealpilot outbox list [--status dead] [--deal brandt]   unfinished events (or any status)
dealpilot outbox show ID                                 one event, with every delivery attempt
dealpilot outbox dead                                    dead events and what each holds back
dealpilot outbox replay ID | --all-dead                  dead -> pending, delivered again
dealpilot outbox skip ID --reason "..."                  give up on a dead event

IDs can be shortened to a unique prefix. Replay is safe: a dead event is the oldest unfinished
event of its deal, and delivery is idempotent and guarded (it never writes over a value that
changed in HubSpot), so replaying can't apply anything out of order or twice.
"""

import asyncio
import getpass
import json
from typing import Annotated

import typer

from dealpilot.cli.db import cli_session
from dealpilot.db.models import OUTBOX_STATUSES, OUTBOX_UNFINISHED, CrmSyncLog, OutboxEvent
from dealpilot.outbox import admin, queue

app = typer.Typer(help="Inspect, replay or skip outbox events (changes owed to HubSpot).")


def _when(event: OutboxEvent) -> str:
    if event.status == "pending":
        return f"next {event.next_attempt_at:%H:%M:%S}"
    if event.status == "delivered" and event.delivered_at:
        return f"done {event.delivered_at:%H:%M:%S}"
    return ""


def _line(row: admin.EventRow) -> str:
    e = row.event
    field = e.payload.get("field", "")
    error = (e.last_error or "").replace("\n", " ")[:70]
    return (
        f"{str(e.id)[:8]} {e.seq:>5} {e.status:9} {(row.deal_name or '?')[:28]:28} "
        f"{e.event_type:17} {field:22} {e.attempts:>3}/{e.failures:<2} {_when(e):14} {error}"
    )


@app.command("list")
def list_events(
    status: Annotated[
        str, typer.Option(help="unfinished (pending, in_flight, dead), all, or one status.")
    ] = "unfinished",
    deal: Annotated[str | None, typer.Option(help="Deal id prefix or part of its name.")] = None,
    limit: int = 50,
) -> None:
    """Events in delivery order."""
    if status == "unfinished":
        statuses: tuple[str, ...] = OUTBOX_UNFINISHED
    elif status == "all":
        statuses = OUTBOX_STATUSES
    elif status in OUTBOX_STATUSES:
        statuses = (status,)
    else:
        raise typer.BadParameter(f"use unfinished, all or one of: {', '.join(OUTBOX_STATUSES)}")

    async def run() -> list[admin.EventRow]:
        async with cli_session() as s:
            return await admin.list_events(s, statuses=statuses, deal=deal, limit=limit)

    rows = asyncio.run(run())
    if not rows:
        typer.echo("no outbox events")
        return
    typer.echo(f"{'id':8} {'seq':>5} {'status':9} {'deal':28} {'event':17} {'field':22} att/fail")
    for row in rows:
        typer.echo(_line(row))


@app.command()
def show(event_id: str) -> None:
    """One event: its payload, and every delivery attempt with its HTTP calls."""

    async def run() -> list[str]:
        async with cli_session() as s:
            try:
                e = await admin.find_event(s, event_id)
            except LookupError as exc:
                raise typer.BadParameter(str(exc)) from None
            lines = [
                f"event       {e.id}  (seq {e.seq})",
                f"deal        {await admin.deal_name(s, e)}  [{e.aggregate_key}]",
                f"type        {e.event_type}",
                f"status      {e.status}  attempts {e.attempts}, failures {e.failures}",
                f"created     {e.created_at:%Y-%m-%d %H:%M:%S}",
                f"next try    {e.next_attempt_at:%Y-%m-%d %H:%M:%S}",
                f"payload     {json.dumps(e.payload)}",
                f"correlation {e.correlation_id}",
            ]
            if e.last_error:
                lines.append(f"last error  {e.last_error}")
            for a in await admin.attempts(s, e.id):
                lines.append(_attempt_line(a))
                lines += [f"      {_call(c)}" for c in a.detail.get("calls", [])]
                if "error" in a.detail:
                    lines.append(f"      {a.detail['error']}")
            for action in await admin.operator_actions(s, e.id):
                reason = action.context.get("reason")
                lines.append(
                    f"  {action.occurred_at:%Y-%m-%d %H:%M} {action.action} by {action.actor_id}"
                    + (f": {reason}" if reason else "")
                )
            return lines

    for line in asyncio.run(run()):
        typer.echo(line)


def _attempt_line(a: CrmSyncLog) -> str:
    line = (
        f"  #{a.detail.get('attempt', '?')} {a.occurred_at:%H:%M:%S} {a.outcome:8} "
        f"http {a.http_status or '-'}  {a.latency_ms} ms"
    )
    if a.hubspot_correlation_id:
        line += f"  hubspot correlation {a.hubspot_correlation_id}"
    return line


def _call(call: dict[str, object]) -> str:
    return f"{call['method']} {call['path']} -> {call['status']} ({call['ms']} ms)"


@app.command()
def dead() -> None:
    """Dead events (the dead-letter queue), and how many events each one holds back."""

    async def run() -> list[admin.EventRow]:
        async with cli_session() as s:
            return await admin.dead_events(s)

    rows = asyncio.run(run())
    if not rows:
        typer.echo("no dead events")
        return
    typer.echo(f"{len(rows)} dead event(s); each holds back the later events of its deal:")
    for row in rows:
        e = row.event
        typer.echo(
            f"  {str(e.id)[:8]} seq {e.seq} {(row.deal_name or '?')[:30]:30} "
            f"{e.payload.get('field', e.event_type):22} holds back {row.blocked}"
        )
        typer.echo(f"      {e.last_error}")
    typer.echo("Fix the cause (see docs/RUNBOOK.md), then: dealpilot outbox replay --all-dead")


@app.command()
def replay(
    event_id: Annotated[str | None, typer.Argument()] = None,
    all_dead: Annotated[bool, typer.Option("--all-dead", help="Replay every dead event.")] = False,
) -> None:
    """Send a dead event again (it becomes pending, with a fresh failure budget)."""
    if (event_id is None) == (not all_dead):
        raise typer.BadParameter("give an event ID or --all-dead")
    actor = getpass.getuser()

    async def run() -> int:
        async with cli_session() as s, s.begin():
            if all_dead:
                ids = await queue.dead_ids(s)
            else:
                assert event_id is not None
                try:
                    event = await admin.find_event(s, event_id)
                except LookupError as exc:
                    raise typer.BadParameter(str(exc)) from None
                if event.status != "dead":
                    raise typer.BadParameter(
                        f"only dead events can be replayed; this one is {event.status}"
                    )
                ids = [event.id]
            for one in ids:
                await queue.replay(s, one, actor=actor)
            return len(ids)

    typer.echo(f"replayed {asyncio.run(run())} event(s); the relay delivers them in order")


@app.command()
def skip(
    event_id: str,
    reason: Annotated[str, typer.Option(help="Why it is given up (kept in the audit log).")],
) -> None:
    """Give up on a dead event, so the later events of its deal can go."""

    async def run() -> None:
        async with cli_session() as s, s.begin():
            try:
                event = await admin.find_event(s, event_id)
            except LookupError as exc:
                raise typer.BadParameter(str(exc)) from None
            if not await queue.skip(s, event.id, actor=getpass.getuser(), reason=reason):
                raise typer.BadParameter(
                    f"only dead events can be skipped; this one is {event.status}"
                )

    asyncio.run(run())
    typer.echo("skipped; if the deal is in HubSpot already, fix the field there if needed")
