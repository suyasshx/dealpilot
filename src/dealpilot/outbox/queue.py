"""The outbox as a queue: claiming events in order, and recording what happened to them.

Lifecycle of one event:
    pending --claim--> in_flight --delivered--> delivered
                                 --conflict---> conflict    (someone changed it in HubSpot)
                                 --429--------> pending     (after Retry-After; not a failure)
                                 --transient--> pending     (after backoff) or dead (limit hit)
                                 --permanent--> dead
    dead --replay--> pending          dead --skip--> skipped
A relay that dies mid-delivery leaves its event in_flight; when the lease expires the next
claim takes it again, and the delivery repeats (every step of it is idempotent).

Order: an event is claimed only when no earlier event (lower seq) for the same aggregate is
pending, in flight or dead. So a deal's events go out one at a time, in seq order, and a
dead event holds back the ones behind it until it is replayed or skipped.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dealpilot.db import audit
from dealpilot.db.models import (
    OUTBOX_UNFINISHED,
    Extraction,
    Interaction,
    OutboxEvent,
    ProposedChange,
)


@dataclass(frozen=True)
class ClaimedEvent:
    id: uuid.UUID
    seq: int
    aggregate_key: str
    event_type: str
    payload: dict[str, Any]
    proposed_change_id: uuid.UUID | None
    attempts: int  # including this one
    failures: int  # before this attempt
    correlation_id: str
    worker_id: str
    claimed_at: datetime


async def claim(session: AsyncSession, *, worker_id: str, lease: timedelta) -> ClaimedEvent | None:
    """Take the next deliverable event, or None. Commit right after.

    SQL, roughly:
        UPDATE outbox SET status='in_flight', attempts=attempts+1, locked_by=..., lease_until=...
        WHERE id = (SELECT o.id FROM outbox o
                    WHERE ((o.status='pending' AND o.next_attempt_at <= now())
                        OR (o.status='in_flight' AND o.lease_until < now()))    -- dead relay
                      AND NOT EXISTS (SELECT 1 FROM outbox e                     -- head of its deal
                                      WHERE e.aggregate_key = o.aggregate_key AND e.seq < o.seq
                                        AND e.status IN ('pending', 'in_flight', 'dead'))
                    ORDER BY o.next_attempt_at, o.seq LIMIT 1
                    FOR UPDATE OF o SKIP LOCKED)
    Two relays can't take two events of one deal: the second event is not the head while the
    first is unfinished, whoever holds it.
    """
    earlier = aliased(OutboxEvent)
    blocked = exists().where(
        earlier.aggregate_key == OutboxEvent.aggregate_key,
        earlier.seq < OutboxEvent.seq,
        earlier.status.in_(OUTBOX_UNFINISHED),
    )
    next_id = (
        select(OutboxEvent.id)
        .where(
            or_(
                and_(OutboxEvent.status == "pending", OutboxEvent.next_attempt_at <= func.now()),
                and_(OutboxEvent.status == "in_flight", OutboxEvent.lease_until < func.now()),
            ),
            ~blocked,
        )
        .order_by(OutboxEvent.next_attempt_at, OutboxEvent.seq)
        .limit(1)
        .with_for_update(skip_locked=True, of=OutboxEvent)
        .scalar_subquery()
    )
    row = (
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == next_id)
            .values(
                status="in_flight",
                attempts=OutboxEvent.attempts + 1,
                locked_by=worker_id,
                lease_until=func.now() + lease,
            )
            .returning(
                OutboxEvent.id,
                OutboxEvent.seq,
                OutboxEvent.aggregate_key,
                OutboxEvent.event_type,
                OutboxEvent.payload,
                OutboxEvent.proposed_change_id,
                OutboxEvent.attempts,
                OutboxEvent.failures,
                OutboxEvent.correlation_id,
                func.now(),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return ClaimedEvent(
        id=row[0],
        seq=row[1],
        aggregate_key=row[2],
        event_type=row[3],
        payload=row[4],
        proposed_change_id=row[5],
        attempts=row[6],
        failures=row[7],
        correlation_id=row[8],
        worker_id=worker_id,
        claimed_at=row[9],
    )


def said_at() -> ColumnElement[datetime]:
    """For a query on the outbox: when the conversation behind a change took place. What a person
    did in HubSpot after that is newer than the change, and wins. A proposal's amount has no
    conversation, so there the approval counts."""
    conversation = (
        select(Interaction.occurred_at)
        .join(Extraction, Extraction.interaction_id == Interaction.id)
        .join(ProposedChange, ProposedChange.extraction_id == Extraction.id)
        .where(ProposedChange.id == OutboxEvent.proposed_change_id)
        .correlate(OutboxEvent)
        .scalar_subquery()
    )
    return func.coalesce(conversation, OutboxEvent.created_at)


def _still_ours(event: ClaimedEvent) -> Any:
    # If our lease expired and another relay claimed the event, attempts and locked_by
    # changed: then we must not touch its state.
    return and_(
        OutboxEvent.id == event.id,
        OutboxEvent.status == "in_flight",
        OutboxEvent.locked_by == event.worker_id,
        OutboxEvent.attempts == event.attempts,
    )


async def lock_if_ours(session: AsyncSession, event: ClaimedEvent) -> bool:
    """False if we lost the lease. If not, no other relay can claim the event until the caller's
    transaction ends."""
    locked = select(OutboxEvent.id).where(_still_ours(event)).with_for_update()
    return await session.scalar(locked) is not None


async def _finish(session: AsyncSession, event: ClaimedEvent, **values: Any) -> bool:
    result = await session.execute(
        update(OutboxEvent)
        .where(_still_ours(event))
        .values(lease_until=None, locked_by=None, **values)
        .returning(OutboxEvent.id)
    )
    return result.scalar_one_or_none() is not None


async def mark_delivered(session: AsyncSession, event: ClaimedEvent) -> bool:
    """False if we lost the lease (the caller rolls back)."""
    return await _finish(
        session, event, status="delivered", delivered_at=func.now(), last_error=None
    )


async def mark_conflict(session: AsyncSession, event: ClaimedEvent, reason: str) -> bool:
    return await _finish(session, event, status="conflict", last_error=reason[:4000])


async def mark_dead(session: AsyncSession, event: ClaimedEvent, error: str) -> bool:
    return await _finish(
        session, event, status="dead", failures=event.failures + 1, last_error=error[:4000]
    )


async def reschedule(
    session: AsyncSession, event: ClaimedEvent, *, delay: float, error: str, failed: bool
) -> bool:
    """Back to pending, due in `delay` seconds. failed: count this attempt as a failure."""
    return await _finish(
        session,
        event,
        status="pending",
        next_attempt_at=func.now() + timedelta(seconds=delay),
        failures=event.failures + (1 if failed else 0),
        last_error=error[:4000],
    )


async def supersede(session: AsyncSession, event_ids: list[uuid.UUID], reason: str) -> None:
    """A person's edit in HubSpot made these approved changes older news: they become
    conflicts. One that is in flight is left to its relay, which looks at HubSpot itself before
    it writes."""
    await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id.in_(event_ids), OutboxEvent.status.in_(("pending", "dead")))
        .values(status="conflict", last_error=reason)
    )


# --- operator actions (dealpilot outbox replay / skip) --------------------------------------


async def replay(session: AsyncSession, event_id: uuid.UUID, *, actor: str) -> bool:
    """Dead -> pending, due now, with a fresh failure budget. False unless it was dead.

    Safe: the event is the head of its deal (dead events block the ones behind them), and
    the delivery is idempotent and guarded, so it can't write over a newer value.
    """
    result = await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id, OutboxEvent.status == "dead")
        .values(status="pending", failures=0, next_attempt_at=func.now())
        .returning(OutboxEvent.id)
    )
    if result.scalar_one_or_none() is None:
        return False
    audit.record(
        session,
        actor_type="operator",
        actor_id=actor,
        action="outbox.replayed",
        entity_type="outbox",
        entity_id=event_id,
    )
    return True


async def skip(session: AsyncSession, event_id: uuid.UUID, *, actor: str, reason: str) -> bool:
    """Dead -> skipped: give up on one event so the deal's later events can go. False unless
    it was dead."""
    result = await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id, OutboxEvent.status == "dead")
        .values(status="skipped")
        .returning(OutboxEvent.id)
    )
    if result.scalar_one_or_none() is None:
        return False
    audit.record(
        session,
        actor_type="operator",
        actor_id=actor,
        action="outbox.skipped",
        entity_type="outbox",
        entity_id=event_id,
        context={"reason": reason},
    )
    return True


async def dead_ids(session: AsyncSession) -> list[uuid.UUID]:
    rows = await session.execute(
        select(OutboxEvent.id).where(OutboxEvent.status == "dead").order_by(OutboxEvent.seq)
    )
    return list(rows.scalars())
