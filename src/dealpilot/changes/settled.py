"""What happens once every change proposed from a call has been decided."""

import uuid

from sqlalchemy import Exists, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db.models import Extraction, ProposedChange
from dealpilot.worker.kinds import DRAFT_FOLLOW_UP
from dealpilot.worker.queue import enqueue


def undecided(call_id: uuid.UUID) -> Exists:
    """Is a change from this call still waiting for a decision? The whole call counts, not one
    extraction: a call can be extracted more than once."""
    return exists().where(
        ProposedChange.extraction_id == Extraction.id,
        ProposedChange.status == "pending",
        Extraction.interaction_id == call_id,
    )


async def draft_follow_up_if_settled(
    session: AsyncSession, extraction_id: uuid.UUID, *, correlation_id: str, max_attempts: int
) -> None:
    """Call this after deciding changes. When none from that call is left open, queue the
    follow-up email: only now is it clear which facts it may use. At most once per extraction."""
    extraction = await session.get(Extraction, extraction_id)
    assert extraction is not None
    if not await session.scalar(select(undecided(extraction.interaction_id))):
        await enqueue(
            session,
            kind=DRAFT_FOLLOW_UP,
            payload={"extraction_id": str(extraction_id)},
            correlation_id=correlation_id,
            max_attempts=max_attempts,
            dedupe_key=f"{DRAFT_FOLLOW_UP}:{extraction_id}",
        )
