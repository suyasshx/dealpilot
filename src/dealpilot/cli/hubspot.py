"""HubSpot commands.

dealpilot hubspot setup                     create DealPilot's properties (safe to rerun)
dealpilot hubspot backfill [--dry-run]      queue every deal not yet in HubSpot (through the outbox)
dealpilot hubspot simulate scenarios        play HubSpot's webhook deliveries against the API:
                                            retries, re-batching, bad signatures; exits 1 on any
                                            surprise
dealpilot hubspot simulate send DEAL FIELD [--times N]
                                            the event for a field's current value, once more

The simulator signs like HubSpot (signature v3, HUBSPOT_CLIENT_SECRETS, for HUBSPOT_WEBHOOK_URL)
and posts to API_BASE_URL, so no tunnel is needed. `send` is for an edit made in HubSpot while
no webhook could arrive: the worker asks HubSpot what the field holds, and who set it.
"""

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
import typer
from sqlalchemy import String, cast, or_, select

from dealpilot.cli.db import cli_session
from dealpilot.core.config import Settings, get_settings
from dealpilot.core.logging import new_correlation_id
from dealpilot.db.models import Deal
from dealpilot.hubspot.client import CrmError, PropertyValue, build_crm_client
from dealpilot.hubspot.mapping import DEAL_FIELDS
from dealpilot.hubspot.setup import run_setup
from dealpilot.hubspot.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from dealpilot.outbox.admin import queue_backfill

app = typer.Typer(help="HubSpot: set up the portal, push existing deals, simulate webhooks.")
simulate = typer.Typer(help="Play HubSpot's webhook deliveries against the running API.")
app.add_typer(simulate, name="simulate")

PATH = "/webhooks/hubspot"


@app.command()
def setup() -> None:
    """Create the DealPilot property group and properties; check stages and standard ones."""
    settings = get_settings()
    client = build_crm_client(settings)
    if client is None:
        raise typer.BadParameter("HUBSPOT_ACCESS_TOKEN is not set (see .env.example)")

    async def run() -> Any:
        try:
            return await run_setup(client)
        finally:
            await client.aclose()

    try:
        report = asyncio.run(run())
    except CrmError as exc:
        typer.echo(f"HubSpot refused: {exc}")
        if exc.status in (401, 403):
            typer.echo("Check the token and the app's scopes (docs/RUNBOOK.md, 'Token revoked').")
        raise typer.Exit(code=1) from None
    for line in report.changed:
        typer.echo(f"+ {line}")
    for line in report.ok:
        typer.echo(f"= {line}")
    for line in report.problems:
        typer.echo(f"! {line}")
    typer.echo(
        f"\n{len(report.changed)} changed, {len(report.ok)} already right, "
        f"{len(report.problems)} problem(s)"
    )
    raise typer.Exit(code=1 if report.problems else 0)


@app.command()
def backfill(
    dry_run: Annotated[bool, typer.Option(help="Count, but queue nothing.")] = False,
) -> None:
    """Queue every deal that isn't in HubSpot yet. The relay creates them, in order."""

    async def run() -> tuple[int, int]:
        async with cli_session() as s:
            counts = await queue_backfill(s, correlation_id=new_correlation_id())
            if dry_run:
                await s.rollback()
            else:
                await s.commit()
            return counts

    queued, waiting = asyncio.run(run())
    verb = "would queue" if dry_run else "queued"
    typer.echo(f"{verb} {queued} deal(s) for HubSpot; {waiting} already waiting in the outbox")
    if get_settings().hubspot_access_token is None:
        typer.echo("note: HUBSPOT_ACCESS_TOKEN is not set, so the worker's relay is off")


# --- webhook simulator -------------------------------------------------------------------


@dataclass
class Delivery:
    name: str
    body: bytes
    headers: dict[str, str]
    expect_status: int
    expect_stored: int | None = None
    expect_duplicates: int | None = None
    result: dict[str, Any] = field(default_factory=dict)


def _hubspot_settings(settings: Settings) -> tuple[str, str]:
    if not settings.hubspot_client_secrets or not settings.hubspot_webhook_url:
        raise typer.BadParameter(
            "set HUBSPOT_CLIENT_SECRETS and HUBSPOT_WEBHOOK_URL (see .env.example)"
        )
    return settings.hubspot_client_secrets[0].get_secret_value(), settings.hubspot_webhook_url


def signed_headers(
    secret: str, url: str, body: bytes, *, timestamp_ms: int | None = None
) -> dict[str, str]:
    ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
    return {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret, "POST", url, body, ts),
    }


def change_event(
    object_id: int,
    prop: str,
    value: str,
    *,
    portal: int,
    event_id: int,
    attempt: int = 0,
    app: int = 1,
) -> dict[str, Any]:
    """A deal.propertyChange event shaped like HubSpot's (a person's edit in the UI)."""
    return {
        "eventId": event_id,
        "subscriptionId": 1,
        "portalId": portal,
        "appId": app,
        "occurredAt": int(time.time() * 1000),
        "subscriptionType": "deal.propertyChange",
        "attemptNumber": attempt,
        "objectId": object_id,
        "propertyName": prop,
        "propertyValue": value,
        "changeSource": "CRM_UI",
        "sourceId": "userId:1",
    }


def build_scenarios(settings: Settings, rng: random.Random | None = None) -> list[Delivery]:
    """Deliveries and what the API should answer. The events are about a deal nobody synced,
    so the worker ignores them without calling HubSpot: safe to run against any setup."""
    secret, url = _hubspot_settings(settings)
    rng = rng or random.Random()  # noqa: S311 - ids for test events, not security
    portal = settings.hubspot_portal_id or 1
    deal, event_id = rng.randrange(10**11, 10**12), rng.randrange(10**9, 10**10)
    first = change_event(deal, "hs_next_step", "Simulated", portal=portal, event_id=event_id)
    second = change_event(
        deal, "dealpilot_champion", "Simulated", portal=portal, event_id=event_id + 1
    )

    def body(*events: dict[str, Any]) -> bytes:
        return json.dumps(list(events)).encode()

    one = body(first)
    retry = body({**first, "attemptNumber": 1})
    rebatched = body({**first, "attemptNumber": 2}, second)
    tampered = one.replace(b"Simulated", b"Simulatex")
    not_events = b'{"eventId": 1}'
    oversized = b"[" + b" " * settings.webhook_max_body_bytes + b"]"
    six_minutes_ago = int(time.time() * 1000) - 360_000
    return [
        Delivery("one event", one, signed_headers(secret, url, one), 200, 1, 0),
        Delivery(
            "same event, retried (attemptNumber 1)",
            retry,
            signed_headers(secret, url, retry),
            200,
            0,
            1,
        ),
        Delivery(
            "retried again, batched with a new event",
            rebatched,
            signed_headers(secret, url, rebatched),
            200,
            1,
            1,
        ),
        Delivery("wrong secret", one, signed_headers("not-the-secret", url, one), 401),
        Delivery(
            "stale timestamp (6 min old)",
            one,
            signed_headers(secret, url, one, timestamp_ms=six_minutes_ago),
            401,
        ),
        Delivery(
            "signed for another URL",
            one,
            signed_headers(secret, "https://elsewhere.example" + PATH, one),
            401,
        ),
        Delivery(
            "tampered body (signed original)", tampered, signed_headers(secret, url, one), 401
        ),
        Delivery("missing signature headers", one, {"Content-Type": "application/json"}, 401),
        Delivery("signed, not JSON", b"{not json", signed_headers(secret, url, b"{not json"), 400),
        Delivery(
            "signed, not an array of events",
            not_events,
            signed_headers(secret, url, not_events),
            400,
        ),
        Delivery("oversized body", oversized, signed_headers(secret, url, oversized), 413),
    ]


def _post(client: httpx.Client, d: Delivery) -> tuple[int, dict[str, Any]]:
    response = client.post(PATH, content=d.body, headers=d.headers)
    try:
        data = response.json()
    except ValueError:
        data = {}
    return response.status_code, data if isinstance(data, dict) else {"body": data}


def _behaved(d: Delivery, status: int, data: dict[str, Any]) -> bool:
    return (
        status == d.expect_status
        and (d.expect_stored is None or data.get("stored") == d.expect_stored)
        and (d.expect_duplicates is None or data.get("duplicates") == d.expect_duplicates)
    )


@simulate.command()
def scenarios() -> None:
    """Valid, retried, re-batched and bad deliveries; exits 1 if any surprises."""
    settings = get_settings()
    deliveries = build_scenarios(settings)
    failures = 0
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        typer.echo(f"{'scenario':44} {'expect':>6} {'got':>4}  result")
        for d in deliveries:
            status, data = _post(client, d)
            ok = _behaved(d, status, data)
            failures += not ok
            note = (
                f"stored={data['stored']} duplicates={data['duplicates']}"
                if "stored" in data
                else str(data.get("detail", ""))
            )
            verdict = "ok " if ok else "BAD"
            typer.echo(f"{d.name:44} {d.expect_status:>6} {status:>4}  {verdict} {note}")
    typer.echo(f"\n{len(deliveries) - failures}/{len(deliveries)} behaved as expected")
    raise typer.Exit(code=1 if failures else 0)


@simulate.command()
def send(
    deal: Annotated[str, typer.Argument(help="Deal id prefix or part of its name.")],
    field_name: Annotated[str, typer.Argument(metavar="FIELD", help="e.g. budget_max_eur")],
    times: Annotated[int, typer.Option(help="Deliver it N times (retries).")] = 1,
) -> None:
    """The webhook for a field's current value, as HubSpot would send it. Use it when an edit
    was made while no webhook could arrive."""
    settings = get_settings()
    secret, url = _hubspot_settings(settings)
    if field_name not in DEAL_FIELDS:
        raise typer.BadParameter(f"unknown field; choose from: {', '.join(DEAL_FIELDS)}")
    prop = DEAL_FIELDS[field_name].property
    crm = build_crm_client(settings)
    if crm is None:
        raise typer.BadParameter("HUBSPOT_ACCESS_TOKEN is not set (see .env.example)")

    async def find() -> tuple[str, PropertyValue]:
        async with cli_session() as s:
            found = list(
                (
                    await s.execute(
                        select(Deal.hubspot_deal_id).where(
                            or_(
                                cast(Deal.id, String).like(f"{deal.lower()}%"),
                                Deal.name.ilike(f"%{deal}%"),
                            )
                        )
                    )
                ).scalars()
            )
        if len(found) != 1 or found[0] is None:
            raise typer.BadParameter(f"{deal!r} must match exactly one deal that is in HubSpot")
        try:
            now = await crm.get_deal_property(found[0], prop)
        finally:
            await crm.aclose()
        if now is None or now.changed_at is None:
            raise typer.BadParameter(f"HubSpot has never had a value for {field_name} here")
        return found[0], now

    hubspot_id, now = asyncio.run(find())
    # An app's own writes are announced with that app's id, so the worker can tell.
    app_id = int(now.source) if now.source and now.source.isdigit() else 1
    event_id = random.randrange(10**9, 10**10)  # noqa: S311 - an id for a test event
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        for attempt in range(times):
            event = change_event(
                int(hubspot_id),
                prop,
                now.value or "",
                portal=settings.hubspot_portal_id or 1,
                event_id=event_id,
                attempt=attempt,
                app=app_id,
            )
            body = json.dumps([event]).encode()
            d = Delivery(f"attempt {attempt}", body, signed_headers(secret, url, body), 200)
            status, data = _post(client, d)
            typer.echo(f"#{attempt} {status} {json.dumps(data)}")
    typer.echo(
        f"HubSpot holds {now.value!r}, set by {now.source} at {now.changed_at:%d %b %H:%M} UTC.\n"
        "What the worker made of it: crm_sync_log."
    )
