"""What happens once every change proposed from a call has been decided."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db.models import Extraction, ProposedChange
from dealpilot.worker.kinds import DRAFT_FOLLOW_UP
from dealpilot.worker.queue import enqueue


async def draft_follow_up_if_settled(
    session: AsyncSession, extraction_id: uuid.UUID, *, correlation_id: str, max_attempts: int
) -> None:
    """Call this after deciding changes. When none from that call is left open, queue the
    follow-up email: only now is it clear which facts it may use. At most once per extraction."""
    # The whole call, not this extraction alone: a call can be extracted more than once.
    call = select(Extraction.interaction_id).where(Extraction.id == extraction_id)
    still_open = await session.scalar(
        select(ProposedChange.id)
        .join(Extraction, Extraction.id == ProposedChange.extraction_id)
        .where(
            Extraction.interaction_id == call.scalar_subquery(), ProposedChange.status == "pending"
        )
        .limit(1)
    )
    if still_open is None:
        await enqueue(
            session,
            kind=DRAFT_FOLLOW_UP,
            payload={"extraction_id": str(extraction_id)},
            correlation_id=correlation_id,
            max_attempts=max_attempts,
            dedupe_key=f"{DRAFT_FOLLOW_UP}:{extraction_id}",
        )
