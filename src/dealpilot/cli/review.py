"""Review proposed CRM changes from the terminal, through the real Slack endpoint.

    dealpilot review list
    dealpilot review approve CHANGE_ID [--as U123]
    dealpilot review reject CHANGE_ID [--as U123]
    dealpilot review edit CHANGE_ID "new value" [--as U123]
    dealpilot review approve-all EXTRACTION_ID [--as U123]

Decisions are sent as Slack interaction payloads, signed with SLACK_SIGNING_SECRET, to
POST /slack/interactions: exactly what Slack would send when a rep clicks a button. So the
full path (signature check, authorization, decision, outbox) runs without a Slack
workspace. IDs can be shortened to a unique prefix.
"""

import asyncio
import uuid
from typing import Annotated

import typer
from sqlalchemy import String, cast, select
from sqlalchemy.orm import aliased

from dealpilot.changes.fields import FIELDS
from dealpilot.cli.slack import AsOpt, click, report, reviewer, send, submit
from dealpilot.core.config import get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.db.models import Deal, Extraction, ProposedChange
from dealpilot.slack.blocks import EDIT_BLOCK, EDIT_CALLBACK

app = typer.Typer(help="List and decide proposed CRM changes (simulates Slack clicks).")


async def _rows(statuses: tuple[str, ...]) -> list[tuple[ProposedChange, str]]:
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as s:
            d = aliased(Deal)
            rows = await s.execute(
                select(ProposedChange, d.name)
                .join(d, d.id == ProposedChange.deal_id)
                .where(ProposedChange.status.in_(statuses))
                .order_by(ProposedChange.created_at)
            )
            return [(c, name) for c, name in rows]
    finally:
        await engine.dispose()


async def _resolve(model: type[ProposedChange] | type[Extraction], prefix: str) -> uuid.UUID:
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as s:
            ids = list(
                (
                    await s.execute(
                        select(model.id).where(cast(model.id, String).like(f"{prefix.lower()}%"))
                    )
                ).scalars()
            )
    finally:
        await engine.dispose()
    if len(ids) != 1:
        raise typer.BadParameter(f"{prefix!r} matches {len(ids)} ids; give more characters")
    return ids[0]


@app.command("list")
def list_changes(
    all_: Annotated[bool, typer.Option("--all", help="Include decided changes.")] = False,
) -> None:
    """Show proposed changes (pending only, unless --all)."""
    statuses = (
        ("pending", "approved", "rejected", "conflict", "superseded") if all_ else ("pending",)
    )
    rows = asyncio.run(_rows(statuses))
    if not rows:
        typer.echo("nothing to review")
        return
    for change, deal_name in rows:
        spec = FIELDS[change.field]
        typer.echo(
            f"{str(change.id)[:8]}  {change.status:10} {deal_name[:32]:32} {spec.label:18} "
            f"{spec.render(change.old_value)} -> {spec.render(change.new_value)}  "
            f"(conf {float(change.confidence):.2f}, {change.risk})"
        )
        typer.echo(f'          "{change.evidence_quote[:110]}"')


@app.command()
def approve(change_id: str, as_: AsOpt = None) -> None:
    """Approve one change."""
    s = get_settings()
    cid = asyncio.run(_resolve(ProposedChange, change_id))
    report(send(s, click("approve", str(cid), reviewer(s, as_))))


@app.command()
def reject(change_id: str, as_: AsOpt = None) -> None:
    """Reject one change."""
    s = get_settings()
    cid = asyncio.run(_resolve(ProposedChange, change_id))
    report(send(s, click("reject", str(cid), reviewer(s, as_))))


@app.command("approve-all")
def approve_all(extraction_id: str, as_: AsOpt = None) -> None:
    """Approve every pending change from one extraction."""
    s = get_settings()
    eid = asyncio.run(_resolve(Extraction, extraction_id))
    report(send(s, click("approve_all", str(eid), reviewer(s, as_))))


@app.command()
def edit(change_id: str, value: str, as_: AsOpt = None) -> None:
    """Apply an edited value instead of the proposed one (same as the Slack edit modal)."""
    s = get_settings()
    cid = asyncio.run(_resolve(ProposedChange, change_id))
    report(send(s, submit(EDIT_CALLBACK, str(cid), {EDIT_BLOCK: value}, reviewer(s, as_))))
