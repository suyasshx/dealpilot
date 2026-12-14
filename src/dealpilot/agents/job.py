"""Job handler: run the extractor on one interaction and store a new extraction version.

The extractor itself never touches the database; this adapter loads its input and saves
its outcome (extraction row + one llm_calls row per API call + audit entry) in the job's
transaction.

Known trade-off: the model call happens while that transaction is open, holding a pooled
connection for up to a minute. Fine at this volume; at 10x, split into a "call" step and a
short "store" step.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.agents.extractor import Extractor, Participant, TranscriptInput
from dealpilot.agents.llm import LlmClient, LlmPermanentError
from dealpilot.agents.prompts import load_prompt
from dealpilot.db import audit
from dealpilot.db.models import Extraction, Interaction, LlmCall
from dealpilot.worker.kinds import PROPOSE_CHANGES
from dealpilot.worker.queue import enqueue
from dealpilot.worker.types import Handler, JobContext, PermanentError

log = logging.getLogger(__name__)


def to_input(interaction: Interaction) -> TranscriptInput:
    return TranscriptInput(
        kind=interaction.kind,
        title=interaction.title,
        occurred_at=interaction.occurred_at,
        participants=tuple(
            Participant(p.get("name"), p["email"], bool(p.get("internal")))
            for p in interaction.participants
        ),
        content=interaction.content,
    )


def make_extract_handler(llm: LlmClient) -> Handler:
    async def extract_interaction(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        interaction = await session.get(Interaction, uuid.UUID(payload["interaction_id"]))
        if interaction is None:
            raise PermanentError(f"interaction {payload['interaction_id']} not found")

        extractor = Extractor(
            llm, ctx.settings, load_prompt(ctx.settings.extraction_prompt_version)
        )
        try:
            outcome = await extractor.extract(to_input(interaction))
        except LlmPermanentError as exc:
            # Bad request, credentials or model name: retrying won't help. Rate limits,
            # server and network errors propagate instead, and the job retries with backoff.
            raise PermanentError(str(exc)) from exc

        # Concurrent runs for one interaction may pick the same number; the unique
        # constraint then fails one of them and its job retries with the next number.
        latest = await session.scalar(
            select(func.max(Extraction.version)).where(Extraction.interaction_id == interaction.id)
        )
        usage = outcome.usage
        extraction = Extraction(
            interaction_id=interaction.id,
            version=(latest or 0) + 1,
            status=outcome.status,
            model=outcome.model,
            prompt_version=outcome.prompt_version,
            schema_version=outcome.schema_version,
            insights=outcome.insights.model_dump(mode="json") if outcome.insights else None,
            dropped_fields=[d.as_dict() for d in outcome.dropped],
            input_tokens=usage.input_tokens
            + usage.cache_read_input_tokens
            + usage.cache_creation_input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=outcome.cost_usd,
            latency_ms=outcome.latency_ms,
            error=outcome.error,
        )
        session.add(extraction)
        await session.flush()

        for call in outcome.calls:
            session.add(
                LlmCall(
                    extraction_id=extraction.id,
                    purpose="extract",
                    model=call.model,
                    request_id=call.request_id,
                    input_tokens=call.usage.input_tokens,
                    output_tokens=call.usage.output_tokens,
                    cache_read_tokens=call.usage.cache_read_input_tokens,
                    cost_usd=call.cost_usd,
                    latency_ms=call.latency_ms,
                    stop_reason=call.stop_reason,
                )
            )
        audit.record(
            session,
            actor_type="llm",
            actor_id=outcome.model,
            action=f"extraction.{outcome.status}",
            entity_type="extraction",
            entity_id=extraction.id,
            context={
                "interaction_id": str(interaction.id),
                "version": extraction.version,
                "prompt_version": outcome.prompt_version,
                "calls": len(outcome.calls),
                "cost_usd": str(outcome.cost_usd),
                "dropped_facts": len(outcome.dropped),
            },
        )
        log.info(
            "extraction stored",
            extra={
                "extraction_id": str(extraction.id),
                "status": outcome.status,
                "version": extraction.version,
                "cost_usd": str(outcome.cost_usd),
                "dropped_facts": len(outcome.dropped),
            },
        )
        if outcome.status == "succeeded":
            # Next step: diff against the deal and propose changes (never write directly).
            await enqueue(
                session,
                kind=PROPOSE_CHANGES,
                payload={"extraction_id": str(extraction.id)},
                correlation_id=ctx.correlation_id,
                max_attempts=ctx.settings.job_max_attempts,
                dedupe_key=f"{PROPOSE_CHANGES}:{extraction.id}",
            )

    return extract_interaction
