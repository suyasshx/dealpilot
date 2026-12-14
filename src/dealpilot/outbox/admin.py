"""Queries and actions behind `dealpilot outbox` and `dealpilot hubspot backfill`.

Each function works inside the caller's session and transaction, so tests run them directly
and the CLI only adds a session and formatting.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import String, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dealpilot.db.models import OUTBOX_UNFINISHED, AuditLog, CrmSyncLog, Deal, OutboxEvent

# "deal:<uuid>" -> the deal: aggregate_key is the only link from an event to its deal.
_DEAL_JOIN = OutboxEvent.aggregate_key == func.concat("deal:", cast(Deal.id, String))


@dataclass(frozen=True)
class EventRow:
    event: OutboxEvent
    deal_name: str | None
    blocked: int = 0  # later unfinished events of the same deal waiting behind this one


async def list_events(
    session: AsyncSession,
    *,
    statuses: Sequence[str],
    deal: str | None = None,
    limit: int = 50,
) -> list[EventRow]:
    """Events in delivery order (seq). deal: an id prefix or part of the deal's name."""
    stmt = (
        select(OutboxEvent, Deal.name)
        .outerjoin(Deal, _DEAL_JOIN)
        .where(OutboxEvent.status.in_(statuses))
        .order_by(OutboxEvent.seq)
        .limit(limit)
    )
    if deal:
        stmt = stmt.where(
            or_(cast(Deal.id, String).like(f"{deal.lower()}%"), Deal.name.ilike(f"%{deal}%"))
        )
    return [EventRow(event, name) for event, name in await session.execute(stmt)]


async def find_event(session: AsyncSession, prefix: str) -> OutboxEvent:
    """The event whose id starts with prefix. LookupError unless exactly one matches."""
    found = list(
        (
            await session.execute(
                select(OutboxEvent)
                .where(cast(OutboxEvent.id, String).like(f"{prefix.lower()}%"))
                .limit(2)
            )
        ).scalars()
    )
    if len(found) != 1:
        raise LookupError(
            f"{prefix!r} matches {'no' if not found else 'more than one'} outbox event"
        )
    return found[0]


async def deal_name(session: AsyncSession, event: OutboxEvent) -> str | None:
    return await session.scalar(select(Deal.name).where(_DEAL_JOIN, OutboxEvent.id == event.id))


async def attempts(session: AsyncSession, event_id: uuid.UUID) -> list[CrmSyncLog]:
    rows = await session.execute(
        select(CrmSyncLog).where(CrmSyncLog.outbox_id == event_id).order_by(CrmSyncLog.id)
    )
    return list(rows.scalars())


async def operator_actions(session: AsyncSession, event_id: uuid.UUID) -> list[AuditLog]:
    rows = await session.execute(
        select(AuditLog)
        .where(AuditLog.entity_type == "outbox", AuditLog.entity_id == event_id)
        .order_by(AuditLog.id)
    )
    return list(rows.scalars())


async def dead_events(session: AsyncSession) -> list[EventRow]:
    """Dead events, each with how many of its deal's later events wait behind it."""
    later = aliased(OutboxEvent)
    blocked = (
        select(func.count())
        .where(
            later.aggregate_key == OutboxEvent.aggregate_key,
            later.seq > OutboxEvent.seq,
            later.status.in_(OUTBOX_UNFINISHED),
        )
        .scalar_subquery()
    )
    rows = await session.execute(
        select(OutboxEvent, Deal.name, blocked)
        .outerjoin(Deal, _DEAL_JOIN)
        .where(OutboxEvent.status == "dead")
        .order_by(OutboxEvent.seq)
    )
    return [EventRow(event, name, int(count)) for event, name, count in rows]


async def queue_backfill(session: AsyncSession, *, correlation_id: str) -> tuple[int, int]:
    """Queue an upsert_deal for every deal not yet in HubSpot. Returns (queued, already
    queued). Running it twice queues nothing new.

    The deal rows are locked, as decide() locks them, so a deal's events keep the order in
    which they were written.
    """
    deals = list(
        (
            await session.execute(
                select(Deal.id)
                .where(Deal.hubspot_deal_id.is_(None))
                .order_by(Deal.created_at)
                .with_for_update()
            )
        ).scalars()
    )
    queued = waiting = 0
    for deal_id in deals:
        key = f"deal:{deal_id}"
        already = await session.scalar(
            select(
                exists().where(
                    and_(
                        OutboxEvent.aggregate_key == key,
                        OutboxEvent.event_type == "upsert_deal",
                        OutboxEvent.status.in_(OUTBOX_UNFINISHED),
                    )
                )
            )
        )
        if already:
            waiting += 1
            continue
        session.add(
            OutboxEvent(
                aggregate_key=key,
                event_type="upsert_deal",
                payload={"deal_id": str(deal_id)},
                correlation_id=correlation_id,
            )
        )
        queued += 1
    await session.flush()
    return queued, waiting
