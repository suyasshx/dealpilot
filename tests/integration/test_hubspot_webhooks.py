"""M4 inbound: HubSpot webhooks -> stored once -> echo / stale / someone's edit -> conflicts."""

import time
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from dealpilot.db.models import (
    AuditLog,
    CrmSyncLog,
    Deal,
    Interaction,
    Job,
    OutboxEvent,
    ProposedChange,
    RawEvent,
    User,
)
from dealpilot.hubspot.client import CrmRateLimited
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.worker import queue as jobs
from dealpilot.worker.kinds import EXTRACT_INTERACTION, PROCESS_HUBSPOT_EVENT
from dealpilot.worker.runner import Worker
from tests.fakes import FakeCrm, FakeSlack
from tests.integration.helpers import (
    Sessions,
    drain_relay,
    fixture_payload,
    hubspot_change,
    hubspot_post,
    post_payload,
    queue_change,
    slack_click,
    slack_post,
    sync_rows,
)

OWNER = "UJONAS"


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


async def deal_now(sessions: Sessions) -> Deal:
    async with sessions() as s:
        return (await s.execute(select(Deal))).scalar_one()


async def proposal(sessions: Sessions, field: str) -> ProposedChange:
    async with sessions() as s:
        return (
            await s.execute(
                select(ProposedChange)
                .where(ProposedChange.field == field)
                .order_by(ProposedChange.created_at.desc())
                .limit(1)
            )
        ).scalar_one()


async def crm_edits(sessions: Sessions) -> list[AuditLog]:
    async with sessions() as s:
        rows = await s.execute(select(AuditLog).where(AuditLog.action == "crm.edit"))
        return list(rows.scalars())


async def count(sessions: Sessions, model: Any, *where: Any) -> int:
    async with sessions() as s:
        return int(await s.scalar(select(func.count()).select_from(model).where(*where)) or 0)


@pytest.fixture
async def synced(
    client: AsyncClient, worker: Worker, relay: OutboxRelay, sessionmaker: Sessions
) -> str:
    """The Brandt call processed (4 changes auto-applied, 6 pending review) and the deal in
    (fake) HubSpot. Returns the deal's HubSpot id."""
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Jonas Weber", email="jonas.weber@complyco.example", slack_user_id=OWNER))
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)
    await drain_relay(relay)
    hubspot_id = (await deal_now(sessionmaker)).hubspot_deal_id
    assert hubspot_id is not None
    return hubspot_id


async def test_an_edit_in_hubspot_makes_the_pending_proposal_a_conflict(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
    fake_slack: FakeSlack,
) -> None:
    occurred = int(time.time() * 1000) - 5_000
    fake_crm.edit(synced, "dealpilot_budget_max_eur", "40000")  # a rep types it in HubSpot
    response = await hubspot_post(
        client, [hubspot_change(synced, "dealpilot_budget_max_eur", "40000", occurred_ms=occurred)]
    )
    assert response.status_code == 200
    assert (response.json()["stored"], response.json()["duplicates"]) == (1, 0)
    await drain(worker)

    assert (await deal_now(sessionmaker)).budget_max_eur == 40000  # HubSpot's value
    [edit] = await crm_edits(sessionmaker)
    assert (edit.actor_type, edit.actor_id, edit.field, edit.old_value, edit.new_value) == (
        "human_crm",
        "userId:864745280",
        "budget_max_eur",
        None,
        40000,
    )
    assert edit.occurred_at == datetime.fromtimestamp(occurred / 1000, tz=UTC)  # HubSpot's time
    assert (await proposal(sessionmaker, "budget_max_eur")).status == "conflict"
    assert fake_slack.updates  # the review message was re-rendered
    [row] = await sync_rows(sessionmaker, "in")
    assert (row.outcome, row.property, row.detail["conflicts"]) == (
        "conflict",
        "dealpilot_budget_max_eur",
        1,
    )

    # Approving it now changes nothing: it is no longer pending.
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))
    assert (await deal_now(sessionmaker)).budget_max_eur == 40000


async def test_a_later_proposal_from_an_older_call_is_a_conflict_up_front(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
    settings: Any,
) -> None:
    # Someone edits the next step in HubSpot (after the call happened)...
    fake_crm.edit(synced, "hs_next_step", "Waiting for legal")
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Waiting for legal")])
    await drain(worker)
    # ...then the call is extracted again: its next step is older news than that edit.
    async with sessionmaker() as s, s.begin():
        interaction = (await s.execute(select(Interaction))).scalar_one()
        await jobs.enqueue(
            s,
            kind=EXTRACT_INTERACTION,
            payload={"interaction_id": str(interaction.id)},
            correlation_id="re-run",
            max_attempts=settings.job_max_attempts,
        )
    await drain(worker)
    change = await proposal(sessionmaker, "next_step")
    assert (change.old_value, change.new_value, change.status) == (
        "Waiting for legal",
        "Send ISO 27001 proposal",
        "conflict",
    )
    assert (await deal_now(sessionmaker)).next_step == "Waiting for legal"


async def test_a_retried_or_rebatched_event_is_stored_once(
    synced: str, client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = hubspot_change(synced, "hs_next_step", "Call back in January", event_id=7)
    other = hubspot_change(synced, "dealpilot_champion", "Petra Brandt", event_id=8)
    first = await hubspot_post(client, [change])
    retry = await hubspot_post(client, [{**change, "attemptNumber": 1}, other])
    assert (first.json()["stored"], first.json()["duplicates"]) == (1, 0)
    assert (retry.json()["stored"], retry.json()["duplicates"]) == (1, 1)
    assert await count(sessionmaker, RawEvent, RawEvent.source == "hubspot") == 2
    assert await count(sessionmaker, Job, Job.kind == PROCESS_HUBSPOT_EVENT) == 2


async def test_our_own_write_coming_back_is_an_echo(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    # The relay wrote the auto-applied next step; HubSpot reports that change back.
    before = await deal_now(sessionmaker)
    await hubspot_post(
        client,
        [hubspot_change(synced, "hs_next_step", "Send ISO 27001 proposal", source_id="12345")],
    )
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert row.outcome == "echo_ignored"
    assert await crm_edits(sessionmaker) == []
    assert (await deal_now(sessionmaker)).row_version == before.row_version  # untouched


async def test_an_older_write_of_ours_behind_a_queued_change_is_an_echo(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal = await deal_now(sessionmaker)
    # A newer approved change is queued but not delivered yet...
    await queue_change(
        sessionmaker, deal.id, "next_step", "Send ISO 27001 proposal", "Book the audit"
    )
    # ...when the echo of our earlier write arrives (HubSpot still holds it).
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Send ISO 27001 proposal")])
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert (row.outcome, row.detail["reason"]) == (
        "echo_ignored",
        "HubSpot is behind DealPilot's queued write",
    )
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"
    await drain_relay(relay)
    assert fake_crm.deals[synced]["hs_next_step"] == "Book the audit"


async def test_a_stale_event_is_ignored(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    fake_crm.edit(synced, "hs_next_step", "Second edit")  # HubSpot has moved on already
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "First edit")])
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert (row.outcome, row.detail["reason"]) == (
        "ignored",
        "stale: changed again since this event",
    )
    assert (await deal_now(sessionmaker)).next_step == "Send ISO 27001 proposal"


async def test_a_queued_change_does_not_overwrite_an_edit_made_meanwhile(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))  # queued: None->30000
    fake_crm.edit(synced, "dealpilot_budget_max_eur", "45000")  # someone, at the same time
    await hubspot_post(client, [hubspot_change(synced, "dealpilot_budget_max_eur", "45000")])
    await drain(worker)  # the webhook arrives first: DealPilot takes HubSpot's value
    await drain_relay(relay)  # the queued write finds 45000, not the None it expected

    assert fake_crm.deals[synced]["dealpilot_budget_max_eur"] == "45000"
    assert (await deal_now(sessionmaker)).budget_max_eur == 45000
    async with sessionmaker() as s:
        event = (
            await s.execute(select(OutboxEvent).where(OutboxEvent.proposed_change_id == change.id))
        ).scalar_one()
    assert event.status == "conflict"


async def test_events_dealpilot_does_not_track_are_ignored_without_calling_hubspot(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    reads = fake_crm.reads
    await hubspot_post(
        client,
        [
            hubspot_change("999999", "hs_next_step", "x", event_id=1),  # not a synced deal
            hubspot_change(synced, "dealname", "Renamed", event_id=2),  # not our property
            {**hubspot_change(synced, "hs_next_step", "x", event_id=3), "portalId": 1},
        ],
    )
    await drain(worker)
    assert [r.outcome for r in await sync_rows(sessionmaker, "in")] == ["ignored"] * 3
    assert fake_crm.reads == reads


async def test_unauthentic_or_malformed_requests_are_rejected_and_not_stored(
    synced: str, client: AsyncClient, sessionmaker: Sessions
) -> None:
    event = hubspot_change(synced, "hs_next_step", "x")
    six_minutes_ago = int(time.time() * 1000) - 360_000
    assert (await hubspot_post(client, [event], secret="wrong")).status_code == 401
    assert (await hubspot_post(client, [event], timestamp_ms=six_minutes_ago)).status_code == 401
    assert (await hubspot_post(client, [], body=b"{not json")).status_code == 400
    assert (await client.post("/webhooks/hubspot", json=[event])).status_code == 401  # unsigned
    assert await count(sessionmaker, RawEvent, RawEvent.source == "hubspot") == 0


async def test_a_rate_limited_lookup_waits_without_using_an_attempt(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    fake_crm.fail("get_deal", CrmRateLimited("429", retry_after=20, status=429))
    fake_crm.edit(synced, "hs_next_step", "Waiting for legal")
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Waiting for legal")])
    await worker.run_once()
    async with sessionmaker() as s:
        job = (await s.execute(select(Job).where(Job.kind == PROCESS_HUBSPOT_EVENT))).scalar_one()
        now = await s.scalar(select(func.now()))
    assert now is not None
    assert (job.status, job.attempts) == ("queued", 0)  # the attempt was given back
    assert (job.run_after - now).total_seconds() > 15
    assert await count(sessionmaker, CrmSyncLog, CrmSyncLog.direction == "in") == 0
