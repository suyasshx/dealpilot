"""Store an authenticated webhook exactly once and enqueue its processing, atomically."""

import hashlib
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db.models import RawEvent
from dealpilot.worker.kinds import PROCESS_RAW_EVENT
from dealpilot.worker.queue import enqueue


class IdempotencyKeyReused(Exception):
    """Same idempotency key, different body: a sender bug we refuse rather than guess about."""


@dataclass(frozen=True)
class StoreResult:
    event_id: uuid.UUID
    duplicate: bool


async def insert_raw_event(
    session: AsyncSession,
    *,
    source: str,
    idempotency_key: str,
    body: bytes,
    headers: dict[str, Any],
    correlation_id: str,
) -> StoreResult:
    """Insert once per (source, idempotency_key), inside the caller's transaction.

    A duplicate returns the original event (duplicate=True); the same key with a different
    body raises IdempotencyKeyReused. Does not commit.
    """
    digest = hashlib.sha256(body).hexdigest()
    event_id = uuid.uuid4()

    # If two deliveries with the same key race, the second INSERT waits on the first
    # transaction's unique-index entry, then does nothing; the SELECT below sees the row.
    inserted = await session.execute(
        pg_insert(RawEvent)
        .values(
            id=event_id,
            source=source,
            idempotency_key=idempotency_key,
            body=body,
            body_sha256=digest,
            headers=headers,
            correlation_id=correlation_id,
        )
        .on_conflict_do_nothing(index_elements=["source", "idempotency_key"])
        .returning(RawEvent.id)
    )
    if inserted.scalar_one_or_none() is not None:
        return StoreResult(event_id=event_id, duplicate=False)
    existing = (
        await session.execute(
            select(RawEvent.id, RawEvent.body_sha256).where(
                RawEvent.source == source, RawEvent.idempotency_key == idempotency_key
            )
        )
    ).one()
    if existing.body_sha256 != digest:
        raise IdempotencyKeyReused(idempotency_key)
    return StoreResult(event_id=existing.id, duplicate=True)


async def store_event(
    session: AsyncSession,
    *,
    source: str,
    idempotency_key: str,
    body: bytes,
    headers: dict[str, Any],
    correlation_id: str,
    max_attempts: int,
) -> StoreResult:
    """Store a webhook and queue its processing, atomically, then commit."""
    try:
        result = await insert_raw_event(
            session,
            source=source,
            idempotency_key=idempotency_key,
            body=body,
            headers=headers,
            correlation_id=correlation_id,
        )
    except IdempotencyKeyReused:
        await session.rollback()
        raise
    if result.duplicate:
        await session.rollback()
        return result

    # Same transaction as the raw event: either both exist or neither does.
    await enqueue(
        session,
        kind=PROCESS_RAW_EVENT,
        payload={"raw_event_id": str(result.event_id)},
        correlation_id=correlation_id,
        max_attempts=max_attempts,
        dedupe_key=f"{PROCESS_RAW_EVENT}:{result.event_id}",
    )
    await session.commit()
    return result
