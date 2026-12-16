"""Job handler: draft the follow-up email for a call whose changes have all been decided."""

import logging
import uuid
from datetime import date
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.agents.ask import Answer
from dealpilot.agents.llm import LlmClient, LlmPermanentError, LlmResponse
from dealpilot.changes.fields import FIELDS
from dealpilot.changes.service import lock_deal
from dealpilot.changes.settled import undecided
from dealpilot.db import audit
from dealpilot.db.models import (
    Account,
    Approval,
    Deal,
    Document,
    Extraction,
    Interaction,
    LlmCall,
    ProposedChange,
)
from dealpilot.documents.follow_up import compose, plain_draft, shareable_facts, write_draft
from dealpilot.documents.service import (
    DraftError,
    customers_on,
    newer_call,
    next_version,
    seller_of,
    tell_slack,
)
from dealpilot.worker.kinds import NOTIFY_DOCUMENT
from dealpilot.worker.types import Handler, JobContext, PermanentError

log = logging.getLogger(__name__)


async def _agreed_next_step(
    session: AsyncSession, call: Interaction
) -> tuple[str | None, date | None]:
    """The next step approved from this call, as it was applied (a rep may have edited it), and
    its date. If the call was extracted more than once, the latest of each counts, but not a
    date that is older than the step: it belonged to the step before."""
    rows = await session.execute(
        select(Extraction.version, ProposedChange.field, Approval.final_value)
        .join(ProposedChange, ProposedChange.extraction_id == Extraction.id)
        .join(Approval, Approval.proposed_change_id == ProposedChange.id)
        .where(
            Extraction.interaction_id == call.id,
            ProposedChange.status == "approved",
            ProposedChange.field.in_(("next_step", "next_step_date")),
        )
        .order_by(Extraction.version)
    )
    latest = {field: (version, FIELDS[field].from_json(value)) for version, field, value in rows}
    step_version, step = latest.get("next_step", (0, None))
    date_version, when = latest.get("next_step_date", (0, None))
    return step, when if date_version >= step_version else None


async def _needs_follow_up(session: AsyncSession, call: Interaction) -> bool:
    """One per call, also if the call is extracted again (a rejected one may be replaced). Only
    once all its changes are decided, and only for the deal's latest call."""
    already = exists().where(
        Document.extraction_id == Extraction.id,
        Extraction.interaction_id == call.id,
        Document.status.in_(("draft", "approved")),
    )
    return not await session.scalar(select(or_(already, undecided(call.id), newer_call(call))))


def _record_calls(session: AsyncSession, calls: list[LlmResponse], **owner: uuid.UUID) -> None:
    for call in calls:
        session.add(
            LlmCall(
                **owner,
                purpose="follow_up",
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


def make_draft_follow_up_handler(llm: LlmClient) -> Handler:
    async def draft_follow_up(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        extraction = await session.get(Extraction, uuid.UUID(payload["extraction_id"]))
        if extraction is None:
            raise PermanentError(f"extraction {payload['extraction_id']} not found")
        interaction = await session.get(Interaction, extraction.interaction_id)
        if interaction is None or interaction.deal_id is None or interaction.kind != "call":
            return  # an email doesn't need a follow-up email
        deal = await session.get(Deal, interaction.deal_id)
        assert deal is not None
        account = await session.get(Account, deal.account_id)
        assert account is not None
        customers = customers_on(interaction, account)
        if not customers or not await _needs_follow_up(session, interaction):
            return
        try:
            seller = await seller_of(session, deal)
        except DraftError as exc:
            log.warning("no follow-up drafted", extra={"deal_id": str(deal.id), "why": str(exc)})
            return

        next_step, when = await _agreed_next_step(session, interaction)
        facts = shareable_facts(deal, interaction.occurred_at.date(), next_step, when)
        try:
            answer = await write_draft(llm, ctx.settings, facts)
        except Exception as exc:
            # Unreachable or overloaded: try again later. On the last try, or when a retry can't
            # help, the rep gets the plain email instead of none.
            last_try = ctx.attempt >= ctx.settings.job_max_attempts
            if not (last_try or isinstance(exc, LlmPermanentError)):
                raise
            answer = Answer("failed", error=f"{type(exc).__name__}: {exc}")
        draft = answer.value or plain_draft(facts)

        # Only now lock the deal: a model can take minutes, and approvals must not wait for it.
        await lock_deal(session, deal.id)
        if not await _needs_follow_up(session, interaction):
            # Meanwhile another job drafted it, the customer called again, or the call was
            # extracted again and has open changes. The draft is dropped, its cost is not.
            _record_calls(session, answer.calls, extraction_id=extraction.id)
            return
        document = Document(
            deal_id=deal.id,
            kind="follow_up_email",
            version=await next_version(session, deal.id, "follow_up_email"),
            extraction_id=extraction.id,
            content=compose(draft, seller, customers, facts).model_dump(mode="json"),
            model=answer.calls[-1].model if answer.value else None,
            prompt_version=ctx.settings.follow_up_prompt_version if answer.value else None,
            created_by="dealpilot",
        )
        session.add(document)
        await session.flush()
        _record_calls(session, answer.calls, document_id=document.id)
        audit.record(
            session,
            actor_type="llm" if answer.value else "system",
            actor_id=document.model or "dealpilot",
            action="document.drafted",
            entity_type="document",
            entity_id=document.id,
            context={
                "kind": document.kind,
                "version": document.version,
                "attempts": len(answer.calls),
                "model_problem": answer.error,
            },
        )
        await tell_slack(session, NOTIFY_DOCUMENT, document.id, ctx.settings)
        log.info(
            "follow-up drafted",
            extra={"document_id": str(document.id), "written_by": document.model or "code"},
        )

    return draft_follow_up
