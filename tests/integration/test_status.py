"""The queries behind `dealpilot status`, on data the real flow has written."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy import func, select, update

from dealpilot.changes.service import decide
from dealpilot.core.config import Settings
from dealpilot.db.models import Job, OutboxEvent, ProposedChange
from dealpilot.ops.status import Status, alarms, load_status
from dealpilot.worker import queue
from dealpilot.worker.kinds import EXTRACT_INTERACTION, PROCESS_HUBSPOT_EVENT
from dealpilot.worker.runner import Worker
from tests.fakes import FakeLlm, brandt_insights
from tests.integration.helpers import Sessions, fixture_payload, post_payload


async def now(sessions: Sessions) -> Status:
    async with sessions() as s:
        return await load_status(s, days=7)


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


async def test_an_empty_database_has_nothing_to_report(sessionmaker: Sessions) -> None:
    assert await now(sessionmaker) == Status(days=7)


async def test_one_call_shows_up_as_cost_dropped_facts_and_decisions(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    data = brandt_insights()  # ten facts
    data["budget"]["quote"] = "30000"  # ... one of them without a usable quote
    fake_llm.script(json.dumps(data))
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)
    async with sessionmaker() as s, s.begin():
        changes = {c.field: c.id for c in await s.scalars(select(ProposedChange))}
        await decide(
            s, changes["stage"], decision="reject", actor_type="human_slack", actor_id="U1"
        )
        await decide(
            s,
            changes["economic_buyer"],
            decision="approve",
            actor_type="human_slack",
            actor_id="U1",
        )

    status = await now(sessionmaker)

    [use] = status.models
    assert (use.purpose, use.model, use.calls) == ("extract", "claude-haiku-5-5", 1)
    assert use.cost_usd == Decimal("0.001150")
    assert (use.median_ms, use.p95_ms, use.cut_off) == (7, 7, 0)
    quality = status.extractions["claude-haiku-5-5 extract.v2"]
    assert (quality.runs, quality.failed, quality.kept) == (1, 0, 9)
    assert quality.dropped == {"too_short": 1}
    assert status.decisions["stage"] == {"reject": 1}
    assert status.decisions["economic_buyer"] == {"approve": 1}
    assert status.decisions["frameworks"] == {"unasked": 1}
    assert status.decisions["compelling_event"] == {"pending": 1}
    assert status.decisions["next_step_date"] == {"pending": 1}
    assert status.proposals.open == 3  # the compelling event, its date and the next step's
    assert status.outbox.open == 4  # three changes filled unasked, and the approved buyer
    assert alarms(status) == []


async def test_stuck_and_dead_work_raises_an_alarm(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, settings: Settings
) -> None:
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)
    async with sessionmaker() as s, s.begin():
        # Its interaction doesn't exist, so the worker gives up on it at once.
        await queue.enqueue(
            s, kind=EXTRACT_INTERACTION, payload={"interaction_id": str(uuid.uuid4())},
            correlation_id="c", max_attempts=settings.job_max_attempts,
        )  # fmt: skip
    await drain(worker)
    an_hour_ago = func.now() - timedelta(hours=1)
    async with sessionmaker() as s, s.begin():
        # A webhook that waits for a valid HubSpot token: queued again and again, never dead.
        waiting = await queue.enqueue(
            s, kind=PROCESS_HUBSPOT_EVENT, payload={}, correlation_id="c", max_attempts=5,
            delay=timedelta(minutes=5),
        )  # fmt: skip
        await s.execute(
            update(Job)
            .where(Job.id == waiting)
            .values(created_at=an_hour_ago, last_error="RetryLater: 401")
        )
        # However long ago a job died: it needs a person until somebody has dealt with it.
        await s.execute(
            update(Job)
            .where(Job.status == "dead")
            .values(finished_at=func.now() - timedelta(days=30))
        )
        # The first of a deal's three changes is dead, so the other two have to wait: one of
        # them for an hour by now, the last one is new. Another deal's change has no such excuse.
        first, *_, last = await s.scalars(select(OutboxEvent.seq).order_by(OutboxEvent.seq))
        s.add(
            OutboxEvent(
                aggregate_key=f"deal:{uuid.uuid4()}", event_type="upsert_deal", payload={},
                correlation_id="c",
            )
        )  # fmt: skip
        await s.flush()
        old = OutboxEvent.seq != last
        await s.execute(update(OutboxEvent).where(old).values(created_at=an_hour_ago))
        await s.execute(update(OutboxEvent).where(OutboxEvent.seq == first).values(status="dead"))

    status = await now(sessionmaker)

    assert (status.jobs.open, status.jobs.stuck, status.dead_jobs) == (1, 1, 1)
    assert [(j.kind, j.status) for j in status.jobs_in_trouble] == [
        ("process_hubspot_event", "queued"),
        ("extract_interaction", "dead"),
    ]
    assert status.jobs_in_trouble[0].error == "RetryLater: 401"
    assert status.jobs_in_trouble[0].age >= timedelta(hours=1)
    assert (status.dead_events, status.held_back) == (1, 2)
    assert (status.outbox.open, status.outbox.stuck) == (3, 1)
    assert [a.split(":")[0] for a in alarms(status)] == [
        "1 dead job(s), see below",
        "1 job(s) open for more than 15 minutes",
        "1 change(s) for HubSpot are dead and hold back 2 more",
        "1 change(s) for HubSpot open for more than 15 minutes",
    ]
