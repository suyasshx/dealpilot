import json
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.cli.simulate import signed_headers
from dealpilot.db.models import Account, CrmSyncLog, Deal, Job, OutboxEvent
from tests.conftest import CALLS_SECRET, EMAILS_SECRET, FIXTURES_DIR

if TYPE_CHECKING:
    from dealpilot.outbox.relay import OutboxRelay
    from dealpilot.worker.runner import Worker
    from tests.fakes import FakeCrm

Sessions = async_sessionmaker[AsyncSession]


async def drain(worker: "Worker") -> None:
    while await worker.run_once():
        pass


def fixture_payload(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return data


async def post_payload(
    client: AsyncClient,
    payload: dict[str, Any],
    *,
    key: str,
    secret: str | None = None,
    body: bytes | None = None,
) -> Response:
    is_call = payload["event_type"] == "call.completed"
    path = "/webhooks/calls" if is_call else "/webhooks/emails"
    secret = secret or (CALLS_SECRET if is_call else EMAILS_SECRET)
    body = body if body is not None else json.dumps(payload).encode()
    return await client.post(path, content=body, headers=signed_headers(secret, body, key=key))


def slack_click(
    action_id: str, value: str, user: str, trigger: str | None = None
) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": trigger or f"t-{action_id}-{value}-{user}",
        "user": {"id": user},
        "response_url": "https://hooks.slack.com/actions/T1/B1/x",
        "token": "legacy-verification-token",
        "actions": [{"action_id": action_id, "value": value}],
    }


def slack_edit(change_id: str, typed: str, user: str, trigger: str = "t-edit") -> dict[str, Any]:
    from dealpilot.slack.blocks import EDIT_ACTION, EDIT_BLOCK, EDIT_CALLBACK

    return {
        "type": "view_submission",
        "trigger_id": trigger,
        "user": {"id": user},
        "view": {
            "callback_id": EDIT_CALLBACK,
            "private_metadata": change_id,
            "state": {"values": {EDIT_BLOCK: {EDIT_ACTION: {"value": typed}}}},
        },
    }


async def slack_post(
    client: AsyncClient, payload: dict[str, Any], *, secret: str | None = None
) -> Response:
    import time
    from urllib.parse import urlencode

    from dealpilot.slack.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
    from tests.conftest import SLACK_SECRET

    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = int(time.time())
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret or SLACK_SECRET, ts, body),
    }
    return await client.post("/slack/interactions", content=body, headers=headers)


# --- outbox / HubSpot -------------------------------------------------------------------


async def drain_relay(relay: "OutboxRelay") -> None:
    while await relay.run_once():
        pass


async def make_deal(sessions: "Sessions", name: str = "Brandt", **fields: Any) -> uuid.UUID:
    """An account with one deal, not yet in HubSpot."""
    async with sessions() as s, s.begin():
        account = Account(
            name=f"{name} GmbH", domain=f"{name.lower()}-{uuid.uuid4().hex[:6]}.example"
        )
        s.add(account)
        await s.flush()
        deal = Deal(account_id=account.id, name=f"{name} - ISO27001", **fields)
        s.add(deal)
        await s.flush()
        return deal.id


async def queue_upsert(sessions: "Sessions", deal_id: uuid.UUID) -> uuid.UUID:
    async with sessions() as s, s.begin():
        event = OutboxEvent(
            aggregate_key=f"deal:{deal_id}",
            event_type="upsert_deal",
            payload={"deal_id": str(deal_id)},
            correlation_id="test-corr",
        )
        s.add(event)
        await s.flush()
        return event.id


async def queue_change(
    sessions: "Sessions", deal_id: uuid.UUID, field: str, old: Any, new: Any
) -> uuid.UUID:
    """What decide() does for an approved change: set the field, add the outbox event."""
    from dealpilot.changes.fields import FIELDS

    async with sessions() as s, s.begin():
        deal = await s.get(Deal, deal_id)
        assert deal is not None
        setattr(deal, field, FIELDS[field].from_json(new))
        event = OutboxEvent(
            aggregate_key=f"deal:{deal_id}",
            event_type="set_deal_property",
            payload={"deal_id": str(deal_id), "field": field, "old": old, "value": new},
            correlation_id="test-corr",
        )
        s.add(event)
        await s.flush()
        return event.id


async def link(
    sessions: "Sessions", relay: "OutboxRelay", crm: "FakeCrm", deal_id: uuid.UUID
) -> str:
    """Create the deal in (fake) HubSpot through the outbox; returns its HubSpot id."""
    await queue_upsert(sessions, deal_id)
    await drain_relay(relay)
    crm.writes.clear()
    async with sessions() as s:
        deal = await s.get(Deal, deal_id)
    assert deal is not None
    assert deal.hubspot_deal_id is not None
    return deal.hubspot_deal_id


async def outbox_events(sessions: "Sessions") -> list[OutboxEvent]:
    async with sessions() as s:
        return list((await s.execute(select(OutboxEvent).order_by(OutboxEvent.seq))).scalars())


async def sync_rows(sessions: "Sessions", direction: str = "out") -> list[CrmSyncLog]:
    async with sessions() as s:
        rows = await s.execute(
            select(CrmSyncLog).where(CrmSyncLog.direction == direction).order_by(CrmSyncLog.id)
        )
        return list(rows.scalars())


async def make_due(sessions: "Sessions") -> None:
    """Skip the wait before the next attempt."""
    async with sessions() as s, s.begin():
        await s.execute(
            update(OutboxEvent)
            .where(OutboxEvent.status == "pending")
            .values(next_attempt_at=func.now())
        )


async def make_jobs_due(sessions: "Sessions") -> None:
    """Skip the wait before waiting jobs run again."""
    async with sessions() as s, s.begin():
        await s.execute(update(Job).where(Job.status == "queued").values(run_after=func.now()))


async def expire_leases(sessions: "Sessions") -> None:
    """As if the relay holding them had died a while ago."""
    async with sessions() as s, s.begin():
        await s.execute(
            update(OutboxEvent)
            .where(OutboxEvent.status == "in_flight")
            .values(lease_until=func.now() - timedelta(seconds=1))
        )


def hubspot_change(
    hubspot_deal_id: str,
    prop: str,
    value: str,
    *,
    event_id: int = 1,
    occurred_ms: int | None = None,
    attempt: int = 0,
    source_id: str = "userId:864745280",
) -> dict[str, Any]:
    """A deal.propertyChange event as HubSpot sends it (a person editing in the UI)."""
    import time

    from tests.conftest import HUBSPOT_APP, HUBSPOT_PORTAL

    return {
        "eventId": event_id,
        "subscriptionId": 42,
        "portalId": HUBSPOT_PORTAL,
        "appId": HUBSPOT_APP,
        "occurredAt": occurred_ms if occurred_ms is not None else int(time.time() * 1000),
        "subscriptionType": "deal.propertyChange",
        "attemptNumber": attempt,
        "objectId": int(hubspot_deal_id),
        "propertyName": prop,
        "propertyValue": value,
        "changeSource": "CRM_UI",
        "sourceId": source_id,
    }


async def hubspot_post(
    client: AsyncClient,
    events: list[dict[str, Any]],
    *,
    secret: str | None = None,
    timestamp_ms: int | None = None,
    body: bytes | None = None,
) -> Response:
    """POST a batch to /webhooks/hubspot, signed (v3) the way HubSpot signs it."""
    import time

    from dealpilot.hubspot.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
    from tests.conftest import HUBSPOT_SECRET, HUBSPOT_WEBHOOK_URL

    body = body if body is not None else json.dumps(events).encode()
    ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret or HUBSPOT_SECRET, "POST", HUBSPOT_WEBHOOK_URL, body, ts),
    }
    return await client.post("/webhooks/hubspot", content=body, headers=headers)
