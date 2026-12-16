"""M4 inbound: HubSpot webhooks -> stored once -> echo / stale / someone's edit -> conflicts."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from dealpilot.api.app import create_app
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
from dealpilot.hubspot.client import CrmPermanentError, CrmRateLimited, CrmTransientError
from dealpilot.hubspot.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from dealpilot.outbox import queue as outbox
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.worker import queue as jobs
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.kinds import EXTRACT_INTERACTION, PROCESS_HUBSPOT_EVENT
from dealpilot.worker.runner import Worker
from tests.conftest import HUBSPOT_SECRET, HUBSPOT_WEBHOOK_URL
from tests.fakes import FakeCrm, FakeLlm, FakeSlack
from tests.integration.helpers import (
    Sessions,
    drain_relay,
    fixture_payload,
    hubspot_change,
    hubspot_post,
    make_deal,
    make_jobs_due,
    post_payload,
    queue_change,
    queue_upsert,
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
        rows = await s.execute(
            select(AuditLog).where(AuditLog.action == "crm.edit").order_by(AuditLog.id)
        )
        return list(rows.scalars())


async def hubspot_job(sessions: Sessions) -> tuple[Job, float]:
    """The one HubSpot job, and how many seconds until it may run again."""
    async with sessions() as s:
        job = (await s.execute(select(Job).where(Job.kind == PROCESS_HUBSPOT_EVENT))).scalar_one()
        now = await s.scalar(select(func.now()))
    assert now is not None
    return job, (job.run_after - now).total_seconds()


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
    when = datetime.fromtimestamp(occurred / 1000, tz=UTC)
    # A rep types it in HubSpot.
    fake_crm.edit(synced, "dealpilot_budget_max_eur", "40000", at=when)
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
    assert edit.occurred_at == when  # HubSpot's time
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
    job, wait = await hubspot_job(sessionmaker)
    assert (job.status, job.attempts) == ("queued", 0)  # it waits for the queued change
    assert wait > 20

    await drain_relay(relay)
    await make_jobs_due(sessionmaker)
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert (row.outcome, row.detail["reason"]) == ("echo_ignored", "DealPilot's own write")
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"
    assert fake_crm.deals[synced]["hs_next_step"] == "Book the audit"


async def test_skipping_a_refused_write_ends_with_hubspots_value(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    sent = "Send ISO 27001 proposal"
    deal = await deal_now(sessionmaker)
    refused = await queue_change(sessionmaker, deal.id, "next_step", sent, "Book the audit")
    fake_crm.fail("update_deal", CrmPermanentError("400 VALIDATION_ERROR", status=400))
    await relay.run_once()
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", sent)])
    await drain(worker)  # the echo of our earlier write waits for the refused one
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"

    async with sessionmaker() as s, s.begin():
        assert await outbox.skip(s, refused, actor="ops", reason="a rule rejects the value")
    await make_jobs_due(sessionmaker)
    await drain(worker)
    assert (await deal_now(sessionmaker)).next_step == sent


async def test_a_late_event_leads_to_the_current_value_once(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    # Alice's edit is announced, but Bob has changed the field again since.
    fake_crm.edit(synced, "hs_next_step", "Bob's edit", by="userId:2")
    for number, value in enumerate(("Alice's edit", "Bob's edit"), start=1):
        await hubspot_post(client, [hubspot_change(synced, "hs_next_step", value, event_id=number)])
    await drain(worker)
    assert (await deal_now(sessionmaker)).next_step == "Bob's edit"
    [edit] = await crm_edits(sessionmaker)  # applied once, and it was Bob's
    assert (edit.new_value, edit.actor_id) == ("Bob's edit", "userId:2")
    repeated = (await sync_rows(sessionmaker, "in"))[-1]
    assert (repeated.outcome, repeated.detail["reason"]) == (
        "ignored",
        "this edit is already applied",
    )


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
    fake_crm.fail("get_deal_property", CrmRateLimited("429", retry_after=20, status=429))
    fake_crm.edit(synced, "hs_next_step", "Waiting for legal")
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Waiting for legal")])
    await worker.run_once()
    job, wait = await hubspot_job(sessionmaker)
    assert (job.status, job.attempts) == ("queued", 0)  # the attempt was given back
    assert wait > 15
    assert await count(sessionmaker, CrmSyncLog, CrmSyncLog.direction == "in") == 0


@pytest.mark.parametrize(
    ("error", "at_least"),
    [
        (CrmPermanentError("401 INVALID_AUTHENTICATION", status=401), 240),  # token revoked
        (CrmPermanentError("403 MISSING_SCOPES", status=403), 240),
        (CrmTransientError("503"), 20),  # HubSpot is down
    ],
)
async def test_an_edit_waits_for_as_long_as_hubspot_cannot_be_read(
    error: Exception,
    at_least: float,
    synced: str,
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
    settings: Any,
) -> None:
    tries = settings.job_max_attempts + 1  # a job that failed this often would be dead
    fake_crm.fail("get_deal_property", error, times=tries)
    fake_crm.edit(synced, "hs_next_step", "Waiting for legal")
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Waiting for legal")])
    for _ in range(tries):
        await worker.run_once()
        job, wait = await hubspot_job(sessionmaker)
        assert (job.status, job.attempts) == ("queued", 0)
        assert wait > at_least
        await make_jobs_due(sessionmaker)
    await drain(worker)  # the token is replaced, or HubSpot is back
    assert (await deal_now(sessionmaker)).next_step == "Waiting for legal"


async def test_a_worker_without_a_token_keeps_the_edit_for_later(
    synced: str,
    client: AsyncClient,
    sessionmaker: Sessions,
    settings: Any,
    fake_llm: FakeLlm,
    fake_slack: FakeSlack,
) -> None:
    no_token = Worker(
        sessionmaker, settings, build_handlers(fake_llm, fake_slack, None), worker_id="no-token"
    )
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Waiting for legal")])
    await no_token.run_once()
    job, wait = await hubspot_job(sessionmaker)
    assert (job.status, job.attempts) == ("queued", 0)
    assert wait > 240


# --- two things at the same moment ------------------------------------------------------


async def test_two_quick_edits_end_with_the_newer_one(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    settings: Any,
    fake_crm: FakeCrm,
    fake_llm: FakeLlm,
    fake_slack: FakeSlack,
) -> None:
    prop = "dealpilot_budget_max_eur"
    other = Worker(
        sessionmaker, settings, build_handlers(fake_llm, fake_slack, fake_crm), worker_id="other"
    )
    second: list[asyncio.Task[bool]] = []

    async def edited_again() -> None:
        # HubSpot just told our worker "40000". Before it can act on that, the value changes
        # and another worker takes the new event.
        fake_crm.edit(synced, prop, "50000")
        await hubspot_post(client, [hubspot_change(synced, prop, "50000", event_id=2)])
        second.append(asyncio.create_task(other.run_once()))
        await asyncio.wait(second, timeout=0.5)  # it waits for its turn on this deal

    fake_crm.edit(synced, prop, "40000")
    await hubspot_post(client, [hubspot_change(synced, prop, "40000", event_id=1)])
    fake_crm.meanwhile("get_deal_property", edited_again)
    await worker.run_once()
    await asyncio.gather(*second)
    assert (await deal_now(sessionmaker)).budget_max_eur == 50000
    assert [e.new_value for e in await crm_edits(sessionmaker)] == [40000, 50000]


async def test_our_write_is_an_echo_even_before_it_is_marked_delivered(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal = await deal_now(sessionmaker)
    await queue_change(
        sessionmaker, deal.id, "next_step", "Send ISO 27001 proposal", "Book the audit"
    )
    await queue_change(sessionmaker, deal.id, "next_step", "Book the audit", "Audit booked")

    async def its_webhook_arrives() -> None:
        await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Book the audit")])
        await drain(worker)

    fake_crm.meanwhile("update_deal", its_webhook_arrives)
    await relay.run_once()  # writes "Book the audit"; HubSpot reports it before we record it
    assert (await deal_now(sessionmaker)).next_step == "Audit booked"  # not set back

    await drain_relay(relay)
    await make_jobs_due(sessionmaker)
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert row.outcome == "echo_ignored"
    assert await crm_edits(sessionmaker) == []
    assert (await deal_now(sessionmaker)).next_step == "Audit booked"
    assert fake_crm.deals[synced]["hs_next_step"] == "Audit booked"


async def test_an_edit_and_a_delivery_that_cross_end_with_one_value(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    prop = "hs_next_step"
    deal = await deal_now(sessionmaker)
    await queue_change(
        sessionmaker, deal.id, "next_step", "Send ISO 27001 proposal", "Book the audit"
    )

    async def a_person_edits_it() -> None:
        # Between the relay's read and its write: the one gap the guard can't close.
        fake_crm.edit(synced, prop, "Waiting for legal")
        await hubspot_post(client, [hubspot_change(synced, prop, "Waiting for legal", event_id=1)])
        await drain(worker)

    async def the_echo_arrives() -> None:
        await hubspot_post(client, [hubspot_change(synced, prop, "Book the audit", event_id=2)])
        await drain(worker)

    fake_crm.meanwhile("get_deal_property", a_person_edits_it)
    fake_crm.meanwhile("update_deal", the_echo_arrives)  # before the write is recorded here
    await relay.run_once()
    assert fake_crm.deals[synced][prop] == "Book the audit"
    assert (await deal_now(sessionmaker)).next_step == "Waiting for legal"

    await make_jobs_due(sessionmaker)
    await drain(worker)  # the write is finished and still doesn't explain the difference
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"


async def test_a_write_that_finishes_while_we_read_hubspot_is_not_an_edit(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal = await deal_now(sessionmaker)
    sent = "Send ISO 27001 proposal"
    await queue_change(sessionmaker, deal.id, "next_step", sent, "Book the audit")
    # HubSpot answers with our earlier value; then the relay delivers the next one, so nothing
    # is queued any more by the time the worker compares.
    fake_crm.meanwhile(
        "get_deal_property", lambda: asyncio.wait_for(drain_relay(relay), timeout=10)
    )
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", sent)])
    await drain(worker)
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"  # not set back

    await make_jobs_due(sessionmaker)
    await drain(worker)  # asked again, HubSpot answers with the newer value
    [row] = await sync_rows(sessionmaker, "in")
    assert row.outcome == "echo_ignored"
    assert await crm_edits(sessionmaker) == []
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"
    assert fake_crm.deals[synced]["hs_next_step"] == "Book the audit"


async def test_an_approval_and_an_edit_at_the_same_moment_do_not_deadlock(
    synced: str, client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = await proposal(sessionmaker, "budget_max_eur")
    async with sessionmaker() as edit, edit.begin():
        # What an edit from HubSpot does: lock the deal...
        deal = await edit.get(Deal, change.deal_id, with_for_update=True)
        assert deal is not None
        approval = asyncio.create_task(
            slack_post(client, slack_click("approve", str(change.id), OWNER))
        )
        await asyncio.wait([approval], timeout=0.5)  # ...while an approval comes in...
        assert not approval.done()
        # ...then lock the proposal. nowait fails if the waiting approval already holds it.
        locked = (
            await edit.execute(
                select(ProposedChange)
                .where(ProposedChange.id == change.id)
                .with_for_update(nowait=True)
            )
        ).scalar_one()
        deal.budget_max_eur = 45000
        locked.status = "conflict"

    assert (await approval).status_code == 200  # it sees what changed while it waited
    assert (await deal_now(sessionmaker)).budget_max_eur == 45000
    assert (await proposal(sessionmaker, "budget_max_eur")).status == "conflict"


async def test_an_approval_does_not_wait_for_hubspot(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    other = await proposal(sessionmaker, "budget_min_eur")

    async def approved_in_slack() -> None:
        # HubSpot is slow to answer the worker. Slack gives up after 3 seconds.
        click = slack_post(client, slack_click("approve", str(other.id), OWNER))
        assert (await asyncio.wait_for(click, timeout=3)).status_code == 200

    fake_crm.edit(synced, "dealpilot_budget_max_eur", "45000")
    await hubspot_post(client, [hubspot_change(synced, "dealpilot_budget_max_eur", "45000")])
    fake_crm.meanwhile("get_deal_property", approved_in_slack)
    await drain(worker)

    deal = await deal_now(sessionmaker)
    assert (deal.budget_min_eur, deal.budget_max_eur) == (other.new_value, 45000)  # both count


# --- changed, and changed back ----------------------------------------------------------


async def test_an_approval_from_before_a_change_and_back_is_not_sent(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    prop = "dealpilot_budget_max_eur"
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))  # queued: None->30000

    # A person sets 45000 and clears it again, before DealPilot has looked at either: HubSpot
    # holds exactly the value the approval started from.
    for number, value in enumerate(("45000", ""), start=1):
        fake_crm.edit(synced, prop, value)
        await hubspot_post(client, [hubspot_change(synced, prop, value, event_id=number)])
    await drain(worker)
    async with sessionmaker() as s:
        event = (
            await s.execute(select(OutboxEvent).where(OutboxEvent.proposed_change_id == change.id))
        ).scalar_one()
    assert (event.status, event.last_error) == (
        "conflict",
        "edited in HubSpot before it was delivered",
    )

    await drain_relay(relay)
    assert fake_crm.deals[synced][prop] == ""
    assert (await deal_now(sessionmaker)).budget_max_eur is None


async def test_a_person_typing_a_queued_value_is_an_edit_not_our_write(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal = await deal_now(sessionmaker)
    sent = "Send ISO 27001 proposal"
    await queue_change(sessionmaker, deal.id, "next_step", sent, "Book the audit")
    await queue_change(sessionmaker, deal.id, "next_step", "Book the audit", "Audit booked")
    fake_crm.edit(synced, "hs_next_step", "Book the audit")  # nothing was delivered yet
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", "Book the audit")])
    await drain(worker)
    await drain_relay(relay)
    assert fake_crm.deals[synced]["hs_next_step"] == "Book the audit"  # the person's choice
    assert (await deal_now(sessionmaker)).next_step == "Book the audit"


async def test_an_edit_counts_from_the_last_time_the_value_was_set(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    # A call that happened before the last of these edits is older news than the edit.
    prop = "hs_next_step"
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)

    async def edit(value: str, minute: int) -> None:
        at = start + timedelta(minutes=minute)
        fake_crm.edit(synced, prop, value, at=at)
        change = hubspot_change(
            synced, prop, value, event_id=minute, occurred_ms=int(at.timestamp() * 1000)
        )
        await hubspot_post(client, [change])

    await edit("Waiting for legal", 1)
    await edit("Call the CFO", 2)
    await edit("Waiting for legal", 3)
    await drain(worker)  # the first event is processed when the third edit is already there
    assert [(e.new_value, e.occurred_at) for e in await crm_edits(sessionmaker)] == [
        ("Waiting for legal", start + timedelta(minutes=3))
    ]

    await edit("Call the CFO", 4)
    await edit("Waiting for legal", 5)
    await drain(worker)  # same value as before, set again
    last = (await crm_edits(sessionmaker))[-1]
    assert (last.new_value, last.occurred_at) == (
        "Waiting for legal",
        start + timedelta(minutes=5),
    )


async def test_a_proposal_from_a_newer_call_survives_a_late_edit(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    prop = "dealpilot_budget_max_eur"  # pending from the call: empty -> 30000
    async with sessionmaker() as s:
        call = (await s.execute(select(Interaction))).scalar_one()
    # We only hear now that a person cleared the field before that call.
    fake_crm.edit(synced, prop, "", at=call.occurred_at - timedelta(hours=1))
    await hubspot_post(client, [hubspot_change(synced, prop, "")])
    await drain(worker)
    assert len(await crm_edits(sessionmaker)) == 1
    assert (await proposal(sessionmaker, "budget_max_eur")).status == "pending"


@pytest.mark.parametrize(
    ("left", "budget"),
    [
        ("", 35000),  # the approvals start from what the edit left, so they go on top of it
        ("45000", 45000),  # they start from something else, so the person's value stands
    ],
)
async def test_a_late_edit_does_not_undo_approvals_from_a_newer_call(
    left: str,
    budget: int,
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    prop = "dealpilot_budget_max_eur"
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))  # queued: None->30000
    await queue_change(sessionmaker, change.deal_id, "budget_max_eur", 30000, 35000)  # and again
    async with sessionmaker() as s:
        call = (await s.execute(select(Interaction))).scalar_one()
    # We only hear now what a person did with the field before that call.
    fake_crm.edit(synced, prop, left, at=call.occurred_at - timedelta(hours=1))
    await hubspot_post(client, [hubspot_change(synced, prop, left)])
    await drain(worker)
    assert len(await crm_edits(sessionmaker)) == 1  # on record either way
    assert (await deal_now(sessionmaker)).budget_max_eur == budget

    await drain_relay(relay)
    assert fake_crm.deals[synced][prop] == str(budget)


@pytest.mark.parametrize(
    ("hours_after_call", "budget"),
    [
        (-1, 35000),  # cleared before the call: both approvals are newer
        (1, None),  # cleared after the call: the person's edit is newer, for the relay as well
    ],
)
async def test_a_late_edit_means_the_same_to_the_worker_and_to_the_relay(
    hours_after_call: int,
    budget: int | None,
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    prop = "dealpilot_budget_max_eur"
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))  # queued: None->30000
    await queue_change(sessionmaker, change.deal_id, "budget_max_eur", 30000, 35000)  # and again
    async with sessionmaker() as s:
        call = (await s.execute(select(Interaction))).scalar_one()

    async def the_relay_is_first() -> None:
        await relay.run_once()

    # A person cleared the field, and we only hear now. While HubSpot tells the worker about it,
    # the relay comes to the first approval; the second one starts from that.
    fake_crm.edit(synced, prop, "", at=call.occurred_at + timedelta(hours=hours_after_call))
    await hubspot_post(client, [hubspot_change(synced, prop, "")])
    fake_crm.meanwhile("get_deal_property", the_relay_is_first)
    await drain(worker)
    assert len(await crm_edits(sessionmaker)) == 1  # the edit is on record either way
    assert (await deal_now(sessionmaker)).budget_max_eur == budget

    await drain_relay(relay)
    assert fake_crm.deals[synced][prop] == (str(budget) if budget else "")


async def test_a_write_skipped_while_we_read_a_late_edit_does_not_count(
    synced: str,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    prop = "dealpilot_budget_max_eur"
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))  # queued: None->30000
    await queue_change(sessionmaker, change.deal_id, "budget_max_eur", 30000, 35000)  # and again
    fake_crm.fail("update_deal", CrmPermanentError("400 VALIDATION_ERROR", status=400))
    await relay.run_once()  # HubSpot refuses the first one
    async with sessionmaker() as s:
        call = (await s.execute(select(Interaction))).scalar_one()
        refused = await s.scalar(select(OutboxEvent.id).where(OutboxEvent.status == "dead"))
    assert refused is not None

    async def someone_skips_it() -> None:
        async with sessionmaker() as s, s.begin():
            assert await outbox.skip(s, refused, actor="ops", reason="a rule rejects the value")

    fake_crm.edit(synced, prop, "", at=call.occurred_at - timedelta(hours=1))
    await hubspot_post(client, [hubspot_change(synced, prop, "")])
    fake_crm.meanwhile("get_deal_property", someone_skips_it)
    await drain(worker)
    await drain_relay(relay)
    # 30000 never reached HubSpot, so the second approval, which starts from it, can't either.
    assert fake_crm.deals[synced][prop] == ""
    assert (await deal_now(sessionmaker)).budget_max_eur is None


async def test_an_approval_from_before_m4_is_compared_with_its_proposal(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    prop = "dealpilot_budget_max_eur"
    change = await proposal(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("approve", str(change.id), OWNER))
    async with sessionmaker() as s, s.begin():
        # As M3 queued it: 25000 -> 30000, and only the proposal knows about the 25000.
        (await s.get_one(ProposedChange, change.id)).old_value = 25000
        event = (
            await s.execute(select(OutboxEvent).where(OutboxEvent.proposed_change_id == change.id))
        ).scalar_one()
        event.payload = {k: v for k, v in event.payload.items() if k != "old"}
        call = (await s.execute(select(Interaction))).scalar_one()

    # A person cleared the field before the call. The approval didn't start from that.
    fake_crm.edit(synced, prop, "", at=call.occurred_at - timedelta(hours=1))
    await hubspot_post(client, [hubspot_change(synced, prop, "")])
    await drain(worker)
    assert (await deal_now(sessionmaker)).budget_max_eur is None
    async with sessionmaker() as s:
        assert (await s.get_one(OutboxEvent, event.id)).status == "conflict"


async def test_a_difference_nothing_explains_is_taken_over_from_hubspot(
    synced: str, client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    # An edit and a delivery crossed: HubSpot has our write, we were left with another value.
    async with sessionmaker() as s, s.begin():
        deal = (await s.execute(select(Deal))).scalar_one()
        sent, deal.next_step = deal.next_step, "What we were left with"
    assert sent is not None
    await hubspot_post(client, [hubspot_change(synced, "hs_next_step", sent)])
    await drain(worker)
    assert (await deal_now(sessionmaker)).next_step == sent
    async with sessionmaker() as s:
        row = (
            await s.execute(select(AuditLog).where(AuditLog.action == "crm.resynced"))
        ).scalar_one()
    assert (row.actor_type, row.old_value, row.new_value) == (
        "system",
        "What we were left with",
        sent,
    )


# --- a deal DealPilot is still creating -------------------------------------------------


async def test_an_edit_before_the_deals_id_is_stored_is_not_lost(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal_id = await make_deal(sessionmaker)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")

    async def a_person_is_quick() -> None:
        # The deal exists in HubSpot, but its id isn't stored here yet.
        hubspot_id, _ = fake_crm.deal_for(deal_id)
        fake_crm.edit(hubspot_id, "dealpilot_champion", "Petra Brandt")
        await hubspot_post(
            client, [hubspot_change(hubspot_id, "dealpilot_champion", "Petra Brandt")]
        )
        await worker.run_once()
        job, wait = await hubspot_job(sessionmaker)
        assert (job.status, job.attempts) == ("queued", 0)
        assert wait > 20

    fake_crm.meanwhile("upsert_deal", a_person_is_quick)
    await relay.run_once()
    await make_jobs_due(sessionmaker)
    await drain(worker)
    assert (await deal_now(sessionmaker)).champion == "Petra Brandt"


async def test_a_deal_whose_first_write_was_skipped_still_takes_edits(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
) -> None:
    deal_id = await make_deal(sessionmaker)
    change = await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    fake_crm.fail("update_deal", CrmPermanentError("400 VALIDATION_ERROR", status=400))
    await relay.run_once()  # the deal is in HubSpot now, but its first change is refused
    async with sessionmaker() as s, s.begin():
        assert await outbox.skip(s, change, actor="ops", reason="a rule rejects the value")

    hubspot_id, _ = fake_crm.deal_for(deal_id)
    fake_crm.edit(hubspot_id, "dealpilot_champion", "Petra Brandt")
    await hubspot_post(client, [hubspot_change(hubspot_id, "dealpilot_champion", "Petra Brandt")])
    await drain(worker)
    assert (await deal_now(sessionmaker)).champion == "Petra Brandt"


async def test_other_peoples_deals_are_still_ignored_while_one_is_being_created(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    await queue_upsert(sessionmaker, await make_deal(sessionmaker))  # waiting to be created
    fake_crm.deals["555"] = {"dealname": "Made in HubSpot"}
    await hubspot_post(client, [hubspot_change("555", "hs_next_step", "x")])
    await drain(worker)
    [row] = await sync_rows(sessionmaker, "in")
    assert (row.outcome, row.detail["reason"]) == ("ignored", "not a deal DealPilot synced")


async def test_a_webhook_url_with_a_query_string_verifies(
    settings: Any, engine: AsyncEngine
) -> None:
    url = f"{HUBSPOT_WEBHOOK_URL}?tenant=1"
    app = create_app(settings.model_copy(update={"hubspot_webhook_url": url}))
    body, now = b"[]", int(time.time() * 1000)
    headers = {
        TIMESTAMP_HEADER: str(now),
        SIGNATURE_HEADER: sign(HUBSPOT_SECRET, "POST", url, body, now),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/webhooks/hubspot?tenant=1", content=body, headers=headers)
    await app.state.engine.dispose()
    assert response.status_code == 200
