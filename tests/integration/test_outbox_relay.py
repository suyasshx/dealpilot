"""M4 outbound: approved changes reach HubSpot through the outbox, at least once, in order."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from dealpilot.db.models import Account, AuditLog, Deal, User
from dealpilot.hubspot.client import CrmPermanentError, CrmRateLimited, CrmTransientError
from dealpilot.outbox import queue
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.worker.runner import Worker
from tests.fakes import FakeCrm
from tests.integration.helpers import (
    Sessions,
    drain_relay,
    expire_leases,
    fixture_payload,
    link,
    make_deal,
    make_due,
    outbox_events,
    post_payload,
    queue_change,
    queue_upsert,
    slack_click,
    slack_post,
    sync_rows,
)

OWNER = "UJONAS"


def updates(crm: FakeCrm, prop: str) -> list[str]:
    """The values written to one property, in order."""
    return [w[2][prop] for w in crm.writes if w[0] == "update_deal" and prop in w[2]]


async def test_approved_changes_reach_hubspot(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Jonas Weber", email="jonas.weber@complyco.example", slack_user_id=OWNER))
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    while await worker.run_once():  # ingest -> extract -> propose (3 auto-applied) -> notify
        pass
    await drain_relay(relay)

    async with sessionmaker() as s:
        deal = (await s.execute(select(Deal))).scalar_one()
        account = await s.get(Account, deal.account_id)
    assert account is not None
    hubspot_id, props = fake_crm.deal_for(deal.id)
    assert deal.hubspot_deal_id == hubspot_id
    assert account.hubspot_company_id in fake_crm.companies
    assert fake_crm.associations == {(hubspot_id, account.hubspot_company_id)}
    assert props["dealstage"] == "appointmentscheduled"
    assert props["dealpilot_frameworks"] == "iso27001"
    assert props["dealpilot_competitors"] == "Certivo"
    assert props["hs_next_step"] == "Send ISO 27001 proposal"
    assert "dealpilot_next_step_date" not in props  # a date waits for the rep

    events = await outbox_events(sessionmaker)
    assert {e.status for e in events} == {"delivered"}
    rows = await sync_rows(sessionmaker)
    assert len(rows) == len(events)  # one row per attempt
    assert {r.outcome for r in rows} == {"ok"}
    assert all(r.detail["calls"] and r.latency_ms is not None for r in rows)

    # The rep approves the budget in Slack: one more event, delivered as a guarded write.
    async with sessionmaker() as s:
        from dealpilot.db.models import ProposedChange

        change = (
            await s.execute(
                select(ProposedChange).where(
                    ProposedChange.field == "budget_max_eur", ProposedChange.status == "pending"
                )
            )
        ).scalar_one()
    await slack_post(client, slack_click("approve", str(change.id), OWNER))
    await drain_relay(relay)
    assert props["dealpilot_budget_max_eur"] == "30000"
    assert (await outbox_events(sessionmaker))[-1].status == "delivered"
    # Production's log lines ran too: a bad one (a reserved name in extra=) raises.
    assert {"changes proposed", "outbox event delivered"} <= set(caplog.messages)


async def test_a_new_deal_replays_its_queued_changes_in_order(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Intro call")
    await queue_change(sessionmaker, deal_id, "next_step", "Intro call", "Send proposal")
    await drain_relay(relay)
    # Created as it was before the queue (no next step), then each change on top.
    assert updates(fake_crm, "hs_next_step") == ["Intro call", "Send proposal"]
    assert len(fake_crm.deals) == 1


async def test_a_crash_between_send_and_mark_delivered_redelivers_without_duplicates(
    relay: OutboxRelay,
    sessionmaker: Sessions,
    fake_crm: FakeCrm,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deal_id = await make_deal(sessionmaker)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")

    class Crash(BaseException):
        """The process dies: nothing after this point runs, nothing is recorded."""

    async def crash(*args: Any, **kwargs: Any) -> bool:
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(queue, "mark_delivered", crash)
        with pytest.raises(Crash):
            await relay.run_once()
    [event] = await outbox_events(sessionmaker)
    assert (event.status, event.attempts) == ("in_flight", 1)  # HubSpot has it, we don't know
    assert updates(fake_crm, "hs_next_step") == ["Send proposal"]

    await expire_leases(sessionmaker)  # the dead relay's lease runs out
    assert await relay.run_once()
    [event] = await outbox_events(sessionmaker)
    assert (event.status, event.attempts) == ("delivered", 2)
    assert len(fake_crm.deals) == 1  # its id was stored before the crash: not created again
    assert len(fake_crm.companies) == 1
    assert updates(fake_crm, "hs_next_step") == ["Send proposal"]  # not written twice
    [row] = await sync_rows(sessionmaker)  # the crashed attempt recorded nothing
    assert row.detail["already_applied"] is True


async def test_a_relay_that_lost_its_lease_does_not_store_a_deals_ids(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await queue_upsert(sessionmaker, deal_id)

    async def it_stalls() -> None:
        # The deal is created, then nothing happens for minutes. Someone deletes it in HubSpot,
        # and another relay takes the event: it will create the deal again, with another id.
        fake_crm.deals.clear()
        await expire_leases(sessionmaker)
        async with sessionmaker() as s, s.begin():
            assert await queue.claim(s, worker_id="relay:other", lease=timedelta(minutes=2))

    fake_crm.meanwhile("upsert_deal", it_stalls)
    await relay.run_once()
    async with sessionmaker() as s:
        assert (await s.get_one(Deal, deal_id)).hubspot_deal_id is None
    [event] = await outbox_events(sessionmaker)
    assert (event.status, event.locked_by) == ("in_flight", "relay:other")  # left alone


async def test_a_write_applied_before_a_timeout_is_not_repeated(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await link(sessionmaker, relay, fake_crm, deal_id)
    await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    fake_crm.fail("update_deal", CrmTransientError("PATCH timed out"), applied=True)

    await relay.run_once()
    event = (await outbox_events(sessionmaker))[-1]
    assert (event.status, event.failures) == ("pending", 1)
    await make_due(sessionmaker)
    await relay.run_once()

    event = (await outbox_events(sessionmaker))[-1]
    assert event.status == "delivered"
    assert updates(fake_crm, "dealpilot_budget_max_eur") == ["30000"]
    assert [r.outcome for r in (await sync_rows(sessionmaker))[-2:]] == ["retry", "ok"]


async def test_a_429_waits_for_retry_after_then_succeeds(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await link(sessionmaker, relay, fake_crm, deal_id)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    fake_crm.fail(
        "update_deal",
        CrmRateLimited("429 RATE_LIMIT", retry_after=30, status=429, correlation_id="rl-1"),
    )

    await relay.run_once()
    event = (await outbox_events(sessionmaker))[-1]
    assert (event.status, event.failures, event.attempts) == ("pending", 0, 1)  # not a failure
    async with sessionmaker() as s:
        now = await s.scalar(select(func.now()))
    assert now is not None
    assert 25 <= (event.next_attempt_at - now).total_seconds() <= 31
    row = (await sync_rows(sessionmaker))[-1]
    assert (row.outcome, row.http_status, row.hubspot_correlation_id) == ("retry", 429, "rl-1")

    assert not await relay.run_once()  # not due yet
    await make_due(sessionmaker)
    assert await relay.run_once()
    assert (await outbox_events(sessionmaker))[-1].status == "delivered"


async def test_nothing_is_claimed_while_hubspot_asks_us_to_wait(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    fake_crm.paused = 5.0  # another call got a 429 a moment ago
    assert not await relay.run_once()
    [event] = await outbox_events(sessionmaker)
    assert (event.status, event.attempts) == ("pending", 0)


async def test_a_permanent_failure_is_dead_blocks_its_deal_and_can_be_replayed(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await link(sessionmaker, relay, fake_crm, deal_id)
    first = await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    second = await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    fake_crm.fail(
        "update_deal",
        CrmPermanentError(
            "PATCH -> 400 VALIDATION_ERROR: Property values were not valid",
            status=400,
            category="VALIDATION_ERROR",
            correlation_id="c-1",
        ),
    )

    await relay.run_once()
    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert by_id[first].status == "dead"
    assert "VALIDATION_ERROR" in (by_id[first].last_error or "")
    row = (await sync_rows(sessionmaker))[-1]
    assert (row.outcome, row.http_status, row.hubspot_correlation_id) == ("dead", 400, "c-1")

    # The deal's next event waits behind the dead one; other deals are not affected.
    assert not await relay.run_once()
    other = await make_deal(sessionmaker, name="Kessler")
    await queue_change(sessionmaker, other, "next_step", None, "Intro call")
    await drain_relay(relay)
    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert by_id[second].status == "pending"

    # Fixed (say, a property option added in HubSpot): replay, and the deal drains in order.
    async with sessionmaker() as s, s.begin():
        assert await queue.replay(s, first, actor="ops")
    await drain_relay(relay)
    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert (by_id[first].status, by_id[second].status) == ("delivered", "delivered")
    _, props = fake_crm.deal_for(deal_id)
    assert (props["hs_next_step"], props["dealpilot_budget_max_eur"]) == ("Send proposal", "30000")
    async with sessionmaker() as s:
        actions = set((await s.execute(select(AuditLog.action))).scalars())
    assert "outbox.replayed" in actions


async def test_skipping_a_dead_event_releases_the_deal(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    await link(sessionmaker, relay, fake_crm, deal_id)
    first = await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    second = await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    fake_crm.fail("update_deal", CrmPermanentError("400", status=400))
    await relay.run_once()

    async with sessionmaker() as s, s.begin():
        assert not await queue.skip(s, second, actor="ops", reason="not dead")  # only dead ones
        assert await queue.skip(s, first, actor="ops", reason="value rejected by a rule")
    await drain_relay(relay)
    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert (by_id[first].status, by_id[second].status) == ("skipped", "delivered")


async def test_a_skipped_change_is_part_of_a_deal_created_later(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    first = await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    fake_crm.fail("upsert_deal", CrmPermanentError("400", status=400))
    await relay.run_once()  # the deal can't be created
    async with sessionmaker() as s, s.begin():
        assert await queue.skip(s, first, actor="ops", reason="can't be delivered")
    await drain_relay(relay)  # the next change creates it
    # Skipping gives up on the delivery, not on the approval: DealPilot still holds the value.
    _, props = fake_crm.deal_for(deal_id)
    assert (props["hs_next_step"], props["dealpilot_budget_max_eur"]) == ("Send proposal", "30000")


async def test_transient_failures_end_dead_after_the_limit(
    sessionmaker: Sessions, settings: Any, fake_crm: FakeCrm
) -> None:
    relay = OutboxRelay(
        sessionmaker, settings.model_copy(update={"outbox_max_failures": 2}), fake_crm, "t"
    )
    deal_id = await make_deal(sessionmaker)
    await link(sessionmaker, relay, fake_crm, deal_id)
    await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    fake_crm.fail("update_deal", CrmTransientError("503"), times=2)

    await relay.run_once()
    await make_due(sessionmaker)
    await relay.run_once()
    event = (await outbox_events(sessionmaker))[-1]
    assert (event.status, event.failures) == ("dead", 2)


async def test_events_of_one_deal_go_out_in_order_across_relays(
    sessionmaker: Sessions, settings: Any, fake_crm: FakeCrm
) -> None:
    deals = [await make_deal(sessionmaker, name=n) for n in ("Brandt", "Kessler", "Lumen")]
    for deal_id in deals:
        previous = None
        for step in ("one", "two", "three"):
            await queue_change(sessionmaker, deal_id, "next_step", previous, step)
            previous = step
    relays = [OutboxRelay(sessionmaker, settings, fake_crm, worker_id=f"r{i}") for i in range(3)]
    await asyncio.gather(*(drain_relay(r) for r in relays))

    for deal_id in deals:
        hubspot_id, props = fake_crm.deal_for(deal_id)
        written = [w[2]["hs_next_step"] for w in fake_crm.writes
                   if w[0] == "update_deal" and w[1] == hubspot_id]  # fmt: skip
        assert written == ["one", "two", "three"]
        assert props["hs_next_step"] == "three"
    assert {e.status for e in await outbox_events(sessionmaker)} == {"delivered"}


async def test_a_value_changed_in_hubspot_is_a_conflict_not_an_overwrite(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    hubspot_id = await link(sessionmaker, relay, fake_crm, deal_id)
    fake_crm.edit(hubspot_id, "hs_next_step", "Waiting for legal")  # not seen by us yet
    first = await queue_change(sessionmaker, deal_id, "next_step", None, "Send proposal")
    second = await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    await drain_relay(relay)

    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert by_id[first].status == "conflict"
    assert by_id[second].status == "delivered"  # a conflict doesn't hold the deal back
    assert fake_crm.deals[hubspot_id]["hs_next_step"] == "Waiting for legal"
    async with sessionmaker() as s:
        conflict = (
            await s.execute(select(AuditLog).where(AuditLog.action == "crm.write_conflict"))
        ).scalar_one()
    assert (conflict.field, conflict.old_value, conflict.new_value) == (
        "next_step",
        None,
        "Send proposal",
    )
    assert conflict.context["hubspot_value"] == "Waiting for legal"


async def test_a_queued_value_typed_by_a_person_meanwhile_is_not_overwritten(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker)
    hubspot_id = await link(sessionmaker, relay, fake_crm, deal_id)
    first = await queue_change(sessionmaker, deal_id, "next_step", None, "Intro call")
    second = await queue_change(sessionmaker, deal_id, "next_step", "Intro call", "Send proposal")
    # Nothing is delivered yet when a person sets the first value by hand. The second change
    # then finds exactly what it expects, but it isn't our write.
    fake_crm.edit(hubspot_id, "hs_next_step", "Intro call")
    await drain_relay(relay)

    by_id = {e.id: e for e in await outbox_events(sessionmaker)}
    assert (by_id[first].status, by_id[second].status) == ("delivered", "conflict")
    assert "changed by a person in the meantime" in (by_id[second].last_error or "")
    assert fake_crm.deals[hubspot_id]["hs_next_step"] == "Intro call"
