"""Job handler: turn a succeeded extraction into proposed changes, then ask for review."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.service import propose_from_extraction
from dealpilot.changes.settled import draft_follow_up_if_settled
from dealpilot.worker.kinds import NOTIFY_REVIEW
from dealpilot.worker.queue import enqueue
from dealpilot.worker.types import JobContext


async def propose_changes(session: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
    extraction_id = uuid.UUID(payload["extraction_id"])
    summary = await propose_from_extraction(session, extraction_id, ctx.settings)
    if summary.created:
        # Also when everything was auto-applied: the rep should see what changed.
        await enqueue(
            session,
            kind=NOTIFY_REVIEW,
            payload={"extraction_id": str(extraction_id)},
            correlation_id=ctx.correlation_id,
            max_attempts=ctx.settings.job_max_attempts,
            dedupe_key=f"{NOTIFY_REVIEW}:{extraction_id}",
        )
    # Also when the call changed nothing: the customer still gets a follow-up.
    await draft_follow_up_if_settled(
        session,
        extraction_id,
        correlation_id=ctx.correlation_id,
        max_attempts=ctx.settings.job_max_attempts,
    )
