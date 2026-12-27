"""Migrations on a database that already has rows. (Every test run migrates an empty one.)"""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from dealpilot.changes.service import decide
from dealpilot.db import audit
from dealpilot.db.models import CrmSyncLog, Document, LlmCall, OutboxEvent, ProposedChange
from tests.conftest import REPO_ROOT
from tests.integration.helpers import Sessions, make_deal


async def migrate(engine: AsyncEngine, action: Callable[..., Any], revision: str) -> None:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.attributes["database_url"] = engine.url.render_as_string(hide_password=False)
    await asyncio.to_thread(action, config, revision)  # env.py starts its own event loop
    await engine.dispose()  # old connections have statements prepared for the old tables


async def test_0003_on_a_database_with_rows(engine: AsyncEngine, sessionmaker: Sessions) -> None:
    # Values only M4 writes.
    async with sessionmaker() as s, s.begin():
        event = {"aggregate_key": "deal:1", "event_type": "set_deal_property"}
        s.add(OutboxEvent(**event, payload={"n": "M4"}, status="conflict", correlation_id="c"))
        s.add(CrmSyncLog(direction="in", object_type="deal", outcome="ignored"))
        audit.record(
            s,
            actor_type="operator",
            action="outbox.skipped",
            entity_type="outbox",
            entity_id=uuid.uuid4(),
        )

    await migrate(engine, command.downgrade, "0002")
    try:
        async with engine.begin() as conn:  # they survive the rollback unchanged...
            assert await conn.scalar(text("SELECT status FROM outbox")) == "conflict"
            assert await conn.scalar(text("SELECT outcome FROM crm_sync_log")) == "ignored"
            assert await conn.scalar(text("SELECT actor_type FROM audit_log")) == "operator"
        with pytest.raises(IntegrityError):  # ...but M3's rule holds for new rows
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO crm_sync_log (direction, object_type, outcome)"
                        " VALUES ('in', 'deal', 'ignored')"
                    )
                )
        # Approved under M3 and never delivered. On disk: newest first.
        async with engine.begin() as conn:
            for hours in (1, 2, 3):
                await conn.execute(
                    text(
                        "INSERT INTO outbox"
                        " (id, aggregate_key, event_type, payload, correlation_id, created_at)"
                        " VALUES (gen_random_uuid(), 'deal:1', 'set_deal_property',"
                        " jsonb_build_object('n', cast(:n AS text)), 'c',"
                        " now() - make_interval(hours => :hours))"
                    ),
                    {"n": f"{hours}h ago", "hours": hours},
                )
    finally:
        await migrate(engine, command.upgrade, "head")

    async with sessionmaker() as s, s.begin():
        s.add(OutboxEvent(**event, payload={"n": "new"}, correlation_id="c"))
    async with engine.begin() as conn:
        rows = await conn.execute(text("SELECT seq, payload->>'n' FROM outbox ORDER BY seq"))
        assert [tuple(r) for r in rows] == [
            (1, "3h ago"),  # oldest first, whatever the order on disk
            (2, "2h ago"),
            (3, "1h ago"),
            (4, "M4"),
            (5, "new"),  # and numbering carries on from there
        ]


async def test_0004_can_be_rolled_back_with_documents(
    engine: AsyncEngine, sessionmaker: Sessions
) -> None:
    deal_id = await make_deal(sessionmaker)
    async with sessionmaker() as s, s.begin():
        document = Document(
            deal_id=deal_id,
            kind="proposal",
            version=1,
            status="approved",
            content={},
            pdf=b"%PDF",
            pdf_sha256="x",
            created_by="U1",
            decided_by="U1",
            decided_at=datetime.now(UTC),
        )
        s.add(document)
        await s.flush()
        s.add(LlmCall(document_id=document.id, purpose="follow_up", model="m"))
        amount = {"deal_id": str(deal_id), "field": "amount_cents", "old": None, "value": 1}
        s.add(
            OutboxEvent(
                aggregate_key=f"deal:{deal_id}",
                event_type="set_deal_property",
                payload=amount,
                correlation_id="c",
            )
        )
    try:
        await migrate(engine, command.downgrade, "0003")
    finally:
        await migrate(engine, command.upgrade, "head")
    async with engine.begin() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM documents")) == 0
        assert await conn.scalar(text("SELECT count(*) FROM llm_calls")) == 0
        # The relay before M5 doesn't know the amount; it would block the deal.
        assert await conn.scalar(text("SELECT status FROM outbox")) == "skipped"


@pytest.mark.parametrize("revision", ["0004", "0002"])  # 0003 replaces the same check
@pytest.mark.usefixtures("called")
async def test_0005_keeps_what_was_decided_on_the_web(
    engine: AsyncEngine, sessionmaker: Sessions, revision: str
) -> None:
    async with sessionmaker() as s, s.begin():
        waiting = select(ProposedChange).where(ProposedChange.status == "pending").limit(1)
        change = (await s.scalars(waiting)).one()
        jonas = "jonas.weber@complyco.example"
        await decide(s, change.id, decision="approve", actor_type="human_web", actor_id=jonas)

    async def decided_on_the_web() -> tuple[int, int]:
        async with engine.begin() as conn:
            approvals = "SELECT count(*) FROM approvals WHERE actor_type = 'human_web'"
            updates = "SELECT count(*) FROM audit_log WHERE actor_type = 'human_web'"
            return (await conn.scalar(text(approvals)), await conn.scalar(text(updates)))

    assert await decided_on_the_web() == (1, 1)
    await migrate(engine, command.downgrade, revision)
    try:
        assert await decided_on_the_web() == (1, 1)
        # The code before M7 knows nobody on the web.
        with pytest.raises(IntegrityError, match="ck_audit_log_actor_type_valid"):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO audit_log"
                        " (actor_type, action, entity_type, entity_id, old_value, new_value)"
                        " VALUES ('human_web', 'x', 'deal', gen_random_uuid(), 'null', 'null')"
                    )
                )
    finally:
        await migrate(engine, command.upgrade, "head")
    assert await decided_on_the_web() == (1, 1)
    async with engine.begin() as conn:  # and every check holds for the old rows, too
        not_valid = "SELECT count(*) FROM pg_constraint WHERE NOT convalidated"
        assert await conn.scalar(text(not_valid)) == 0
