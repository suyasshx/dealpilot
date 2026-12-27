"""Proposed changes: create them from an extraction, and apply decisions about them.

This is the only code path that writes extracted facts to a deal, and it does so only for
an approved change. An approval writes, in ONE transaction:
  approvals row + proposed_changes.status + the deal field + audit_log + outbox event
so the CRM sync (outbox, M4) can never miss an approved change or send an unapproved one.
"""

import logging
import uuid
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.agents.schema import DealInsights
from dealpilot.changes.diff import diff
from dealpilot.changes.fields import FIELDS, Json
from dealpilot.changes.policy import POLICY_ID, assess
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.db import audit
from dealpilot.db.models import (
    Approval,
    AuditLog,
    Deal,
    Extraction,
    Interaction,
    OutboxEvent,
    ProposedChange,
)

log = logging.getLogger(__name__)

ActorType = Literal["human_slack", "human_web", "policy"]
Outcome = Literal["approved", "edited", "rejected", "conflict", "already_decided", "not_found"]


@dataclass(frozen=True)
class ProposalSummary:
    created: int = 0
    auto_applied: int = 0
    pending: int = 0
    conflicts: int = 0


@dataclass(frozen=True)
class DecisionResult:
    outcome: Outcome
    change: ProposedChange | None


def _same(a: Json, b: Json) -> bool:
    return bool(a == b)


async def human_crm_edit_since(
    session: AsyncSession, deal_id: uuid.UUID, field: str, since: object
) -> bool:
    """Was this deal field edited by a person in the CRM after the conversation happened?
    Then the conversation is older news than the CRM, and we must not overwrite it.
    (Rows come from HubSpot webhooks in M4.)"""
    found = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.entity_type == "deal",
            AuditLog.entity_id == deal_id,
            AuditLog.field == field,
            AuditLog.actor_type == "human_crm",
            AuditLog.occurred_at > since,
        )
        .limit(1)
    )
    return found is not None


async def propose_from_extraction(
    session: AsyncSession, extraction_id: uuid.UUID, settings: Settings
) -> ProposalSummary:
    extraction = await session.get(Extraction, extraction_id)
    if extraction is None or extraction.status != "succeeded" or extraction.insights is None:
        return ProposalSummary()
    interaction = await session.get(Interaction, extraction.interaction_id)
    if interaction is None or interaction.deal_id is None:
        return ProposalSummary()
    # Lock the deal: proposals are computed against its current values.
    deal = await session.get(Deal, interaction.deal_id, with_for_update=True)
    assert deal is not None

    current = {name: spec.to_json(getattr(deal, name)) for name, spec in FIELDS.items()}
    changes = diff(current, DealInsights.model_validate(extraction.insights))

    created = auto = conflicts = 0
    for ch in changes:
        # A newer conversation replaces any still-undecided proposal for the same field.
        superseded = await session.execute(
            update(ProposedChange)
            .where(
                ProposedChange.deal_id == deal.id,
                ProposedChange.field == ch.field,
                ProposedChange.status == "pending",
            )
            .values(status="superseded")
            .returning(ProposedChange.id)
        )
        for (old_id,) in superseded:
            audit.record(
                session,
                actor_type="system",
                action="change.superseded",
                entity_type="proposed_change",
                entity_id=old_id,
            )

        verdict = assess(
            ch,
            auto_apply_enabled=settings.auto_apply_enabled,
            min_confidence=settings.auto_apply_min_confidence,
        )
        conflict = await human_crm_edit_since(session, deal.id, ch.field, interaction.occurred_at)
        change = ProposedChange(
            extraction_id=extraction.id,
            deal_id=deal.id,
            field=ch.field,
            old_value=ch.old,
            new_value=ch.new,
            evidence_quote=ch.quote,
            confidence=Decimal(str(round(ch.confidence, 3))),
            risk=verdict.risk,
            status="conflict" if conflict else "pending",
        )
        session.add(change)
        await session.flush()
        created += 1
        audit.record(
            session,
            actor_type="llm",
            actor_id=extraction.model,
            action="change.proposed",
            entity_type="proposed_change",
            entity_id=change.id,
            field=ch.field,
            old=ch.old,
            new=ch.new,
            context={
                "deal_id": str(deal.id),
                "extraction_id": str(extraction.id),
                "risk": verdict.risk,
                "reason": verdict.reason,
                "conflict": conflict,
            },
        )
        if conflict:
            conflicts += 1
        elif verdict.auto_apply:
            result = await decide(
                session, change.id, decision="approve", actor_type="policy", actor_id=POLICY_ID
            )
            auto += result.outcome == "approved"

    summary = ProposalSummary(created, auto, created - auto - conflicts, conflicts)
    # Nested, because logging refuses an extra called "created" (a LogRecord attribute).
    log.info(
        "changes proposed",
        extra={"extraction_id": str(extraction_id), "changes": asdict(summary)},
    )
    return summary


async def lock_deal(session: AsyncSession, deal_id: uuid.UUID) -> Deal:
    """Lock the deal and see it as it is now. Every decision about a deal starts here, before
    it locks anything else: an edit from HubSpot locks in the same order, so the two wait for
    each other instead of deadlocking."""
    # populate_existing: the caller may have loaded the deal already, and it can have changed
    # while we waited. (session.get() with a lock would raise StaleDataError then.)
    stmt = select(Deal).where(Deal.id == deal_id).with_for_update()
    result = await session.execute(stmt.execution_options(populate_existing=True))
    return result.scalar_one()


async def write_field(
    session: AsyncSession,
    deal: Deal,
    field: str,
    value: Json,
    *,
    actor_type: ActorType,
    actor_id: str,
    context: dict[str, Json],
    proposed_change_id: uuid.UUID | None = None,
) -> None:
    """Write an approved value to a (locked) deal, with the audit entry and the outbox event
    that takes it to HubSpot, in the caller's transaction."""
    spec = FIELDS[field]
    old = spec.to_json(getattr(deal, field))
    setattr(deal, field, spec.from_json(value))
    audit.record(
        session,
        actor_type=actor_type,
        actor_id=actor_id,
        action="deal.field_updated",
        entity_type="deal",
        entity_id=deal.id,
        field=field,
        old=old,
        new=value,
        context=context,
    )
    session.add(
        OutboxEvent(
            aggregate_key=f"deal:{deal.id}",
            event_type="set_deal_property",
            proposed_change_id=proposed_change_id,
            # "old" is what the CRM should still hold when this is delivered; the relay
            # writes only if it does (a guarded write, ADR-007).
            payload={"deal_id": str(deal.id), "field": field, "old": old, "value": value},
            correlation_id=correlation_id_var.get() or "",
            # The moment of the approval: for an amount, an edit in HubSpot is older or newer than
            # this. The default, now(), is when the transaction began, before it waited for the
            # deal.
            created_at=func.clock_timestamp(),
        )
    )
    await session.flush()  # surfaces a concurrent deal update (row_version) right here


async def decide(
    session: AsyncSession,
    change_id: uuid.UUID,
    *,
    decision: Literal["approve", "edit", "reject"],
    actor_type: ActorType,
    actor_id: str,
    edited_value: Json = None,
    raw_event_id: uuid.UUID | None = None,
) -> DecisionResult:
    """Record a decision and, if approved, apply it. Safe to call twice (a double click):
    the second call returns already_decided and changes nothing."""
    deal_id = await session.scalar(
        select(ProposedChange.deal_id).where(ProposedChange.id == change_id)
    )
    if deal_id is None:
        return DecisionResult("not_found", None)
    deal = await lock_deal(session, deal_id)
    change = (
        await session.execute(
            select(ProposedChange)
            .where(ProposedChange.id == change_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if change.status != "pending":
        return DecisionResult("already_decided", change)

    if decision == "reject":
        session.add(
            Approval(
                proposed_change_id=change.id,
                decision="reject",
                final_value=None,
                actor_type=actor_type,
                actor_id=actor_id,
                raw_event_id=raw_event_id,
            )
        )
        change.status = "rejected"
        audit.record(
            session,
            actor_type=actor_type,
            actor_id=actor_id,
            action="change.rejected",
            entity_type="proposed_change",
            entity_id=change.id,
            field=change.field,
        )
        return DecisionResult("rejected", change)

    spec = FIELDS[change.field]
    final = edited_value if decision == "edit" else change.new_value
    current = spec.to_json(getattr(deal, change.field))
    if not _same(current, change.old_value):
        # The field changed after this proposal was made (another approval, or a person).
        # Applying it now would silently overwrite that; flag it instead.
        change.status = "conflict"
        audit.record(
            session,
            actor_type=actor_type,
            actor_id=actor_id,
            action="change.conflict",
            entity_type="proposed_change",
            entity_id=change.id,
            field=change.field,
            old=change.old_value,
            new=current,
            context={"reason": "deal changed since proposal"},
        )
        return DecisionResult("conflict", change)

    session.add(
        Approval(
            proposed_change_id=change.id,
            decision=decision,
            final_value=final,
            actor_type=actor_type,
            actor_id=actor_id,
            raw_event_id=raw_event_id,
        )
    )
    change.status = "approved"
    await write_field(
        session,
        deal,
        change.field,
        final,
        actor_type=actor_type,
        actor_id=actor_id,
        context={"proposed_change_id": str(change.id), "decision": decision},
        proposed_change_id=change.id,
    )
    return DecisionResult("edited" if decision == "edit" else "approved", change)
