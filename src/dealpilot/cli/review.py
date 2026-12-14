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
import json
import time
import uuid
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
import typer
from sqlalchemy import String, cast, select
from sqlalchemy.orm import aliased

from dealpilot.changes.fields import FIELDS
from dealpilot.core.config import Settings, get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.db.models import Deal, Extraction, ProposedChange
from dealpilot.slack.blocks import EDIT_ACTION, EDIT_BLOCK, EDIT_CALLBACK
from dealpilot.slack.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign

app = typer.Typer(help="List and decide proposed CRM changes (simulates Slack clicks).")
AsOpt = Annotated[str | None, typer.Option("--as", help="Slack user id of the reviewer.")]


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


def _reviewer(settings: Settings, given: str | None) -> str:
    if given:
        return given
    if settings.slack_admin_user_ids:
        return settings.slack_admin_user_ids[0]
    raise typer.BadParameter("pass --as SLACK_USER_ID (or set SLACK_ADMIN_USER_IDS)")


def _send(settings: Settings, payload: dict[str, Any]) -> httpx.Response:
    if settings.slack_signing_secret is None:
        raise typer.BadParameter("SLACK_SIGNING_SECRET is not set (see .env.example)")
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = int(time.time())
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(settings.slack_signing_secret.get_secret_value(), ts, body),
    }
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        return client.post("/slack/interactions", content=body, headers=headers)


def _click(action_id: str, value: str, user: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": f"cli.{uuid.uuid4().hex}",
        "user": {"id": user},
        "actions": [{"action_id": action_id, "value": value}],
    }


def _report(response: httpx.Response) -> None:
    body = response.text.strip()
    typer.echo(f"{response.status_code} {body}" if body else str(response.status_code))
    if response.status_code != 200:
        raise typer.Exit(code=1)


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
    _report(_send(s, _click("approve", str(cid), _reviewer(s, as_))))


@app.command()
def reject(change_id: str, as_: AsOpt = None) -> None:
    """Reject one change."""
    s = get_settings()
    cid = asyncio.run(_resolve(ProposedChange, change_id))
    _report(_send(s, _click("reject", str(cid), _reviewer(s, as_))))


@app.command("approve-all")
def approve_all(extraction_id: str, as_: AsOpt = None) -> None:
    """Approve every pending change from one extraction."""
    s = get_settings()
    eid = asyncio.run(_resolve(Extraction, extraction_id))
    _report(_send(s, _click("approve_all", str(eid), _reviewer(s, as_))))


@app.command()
def edit(change_id: str, value: str, as_: AsOpt = None) -> None:
    """Apply an edited value instead of the proposed one (same as the Slack edit modal)."""
    s = get_settings()
    cid = asyncio.run(_resolve(ProposedChange, change_id))
    payload = {
        "type": "view_submission",
        "trigger_id": f"cli.{uuid.uuid4().hex}",
        "user": {"id": _reviewer(s, as_)},
        "view": {
            "callback_id": EDIT_CALLBACK,
            "private_metadata": str(cid),
            "state": {
                "values": {EDIT_BLOCK: {EDIT_ACTION: {"type": "plain_text_input", "value": value}}}
            },
        },
    }
    _report(_send(s, payload))
