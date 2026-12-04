import uuid

import pytest
from sqlalchemy import delete, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.db import audit
from dealpilot.db.models import AuditLog, RawEvent

Sessions = async_sessionmaker[AsyncSession]


async def seed(sessions: Sessions) -> None:
    async with sessions() as s, s.begin():
        s.add(
            RawEvent(
                source="email",
                idempotency_key="k",
                body=b"{}",
                body_sha256="x",
                headers={},
                correlation_id="c",
            )
        )
        audit.record(s, actor_type="system", action="x", entity_type="t", entity_id=uuid.uuid4())


@pytest.mark.parametrize(
    "statement",
    [
        update(RawEvent).values(body=b"rewritten"),
        delete(RawEvent),
        update(AuditLog).values(action="covered up"),
        delete(AuditLog),
    ],
    ids=["update raw_events", "delete raw_events", "update audit_log", "delete audit_log"],
)
async def test_history_tables_reject_changes(sessionmaker: Sessions, statement: object) -> None:
    await seed(sessionmaker)
    async with sessionmaker() as s:
        with pytest.raises(DBAPIError, match="append-only"):
            await s.execute(statement)  # type: ignore[call-overload]
