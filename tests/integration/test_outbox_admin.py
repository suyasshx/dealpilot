"""The queries and actions behind `dealpilot outbox` and `dealpilot hubspot backfill`."""

import pytest

from dealpilot.db.models import OUTBOX_UNFINISHED
from dealpilot.hubspot.client import CrmPermanentError
from dealpilot.outbox import admin
from dealpilot.outbox.relay import OutboxRelay
from tests.fakes import FakeCrm
from tests.integration.helpers import (
    Sessions,
    drain_relay,
    link,
    make_deal,
    outbox_events,
    queue_change,
)


async def test_backfill_queues_each_unsynced_deal_once(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    synced = await make_deal(sessionmaker, name="Lumen")
    await link(sessionmaker, relay, fake_crm, synced)
    await make_deal(sessionmaker, name="Brandt")
    await make_deal(sessionmaker, name="Kessler")

    async with sessionmaker() as s, s.begin():
        assert await admin.queue_backfill(s, correlation_id="c") == (2, 0)
    async with sessionmaker() as s, s.begin():
        assert await admin.queue_backfill(s, correlation_id="c") == (0, 2)  # still waiting
    await drain_relay(relay)
    async with sessionmaker() as s, s.begin():
        assert await admin.queue_backfill(s, correlation_id="c") == (0, 0)  # all in HubSpot
    assert len(fake_crm.deals) == 3


async def test_dead_events_show_what_they_hold_back(
    relay: OutboxRelay, sessionmaker: Sessions, fake_crm: FakeCrm
) -> None:
    deal_id = await make_deal(sessionmaker, name="Brandt")
    await link(sessionmaker, relay, fake_crm, deal_id)
    head = await queue_change(sessionmaker, deal_id, "next_step", None, "one")
    await queue_change(sessionmaker, deal_id, "next_step", "one", "two")
    await queue_change(sessionmaker, deal_id, "budget_max_eur", None, 30000)
    fake_crm.fail("update_deal", CrmPermanentError("400", status=400))
    await drain_relay(relay)

    async with sessionmaker() as s:
        [dead] = await admin.dead_events(s)
        unfinished = await admin.list_events(s, statuses=OUTBOX_UNFINISHED, deal="brand")
        nobody = await admin.list_events(s, statuses=OUTBOX_UNFINISHED, deal="kessler")
        found = await admin.find_event(s, str(head)[:8])
        with pytest.raises(LookupError, match="no outbox event"):
            await admin.find_event(s, "ffffffff-none")
    assert (dead.event.id, dead.blocked, dead.deal_name) == (head, 2, "Brandt - ISO27001")
    assert [r.event.status for r in unfinished] == ["dead", "pending", "pending"]
    assert nobody == []
    assert found.id == head
    assert len(await outbox_events(sessionmaker)) == 4  # the link's upsert, then three changes
