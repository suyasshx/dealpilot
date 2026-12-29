"""What the pages and the JSON API show about deals. Read-only, and the same for both."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import (
    ColumnElement,
    RowMapping,
    Select,
    SQLColumnExpression,
    String,
    and_,
    case,
    cast,
    exists,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.fields import FIELDS
from dealpilot.db.models import (
    Account,
    Approval,
    AuditLog,
    Deal,
    Document,
    Extraction,
    Interaction,
    Job,
    JobRun,
    OutboxEvent,
    ProposedChange,
    User,
)
from dealpilot.review.service import Reviewer
from dealpilot.worker.kinds import EXTRACT_INTERACTION, PROPOSE_CHANGES

HISTORY_LENGTH = 50
# The audit entries worth reading in a deal's history. What was proposed is on the page anyway.
HISTORY = (
    "deal.created",
    "deal.field_updated",
    "crm.edit",
    "crm.resynced",
    "crm.write_conflict",
    "change.rejected",
    "change.conflict",
    "document.drafted",
    "document.approved",
    "document.rejected",
    "document.outdated",
)


class DealSummary(BaseModel):
    id: uuid.UUID
    name: str
    account: str
    employees: int | None
    country: str | None
    owner: str | None
    stage: str
    amount_cents: int | None
    waiting: int  # changes and documents a person still has to decide
    you_may_decide: bool
    hubspot: Literal["up_to_date", "on_its_way", "stuck", "not_there"]
    hubspot_deal_id: str | None
    last_contact: datetime | None


class Conversation(BaseModel):
    id: uuid.UUID
    kind: Literal["call", "email"]
    title: str | None
    occurred_at: datetime
    # How the last attempt to read it went. Only after "done", no change means that there is none.
    reading: Literal["in_progress", "done", "failed"]


class Decided(BaseModel):
    decision: Literal["approve", "edit", "reject"]
    value: Any  # what was applied; null after a rejection
    by: str
    at: datetime


class Change(BaseModel):
    """One proposed change to one field, with the sentence it comes from."""

    id: uuid.UUID
    conversation_id: uuid.UUID
    field: str
    label: str
    old_value: Any
    new_value: Any
    quote: str
    confidence: float
    risk: Literal["low", "high"]
    status: Literal["pending", "approved", "rejected", "superseded", "conflict"]
    decision: Decided | None
    # Its delivery to HubSpot, once approved (the outbox event's status).
    hubspot: str | None


class DocumentView(BaseModel):
    """A follow-up email or a proposal. content: documents/content.py."""

    id: uuid.UUID
    kind: Literal["follow_up_email", "proposal"]
    version: int
    status: Literal["draft", "approved", "rejected", "superseded"]
    content: dict[str, Any]
    written_by: str | None  # the model, or null if code wrote it
    created_at: datetime
    decided_by: str | None
    decided_at: datetime | None


class HistoryEntry(BaseModel):
    at: datetime
    by: str
    action: str
    field: str | None
    old_value: Any
    new_value: Any
    document: str | None  # its kind, if the entry is about one


class DealDetail(BaseModel):
    deal: DealSummary
    fields: dict[str, Any]  # every field DealPilot keeps in sync, as it is now
    conversations: list[Conversation]  # newest first
    changes: list[Change]  # by conversation, then in the order of the fields
    documents: list[DocumentView]  # newest first
    history: list[HistoryEntry]  # newest first, the last 50


def _summaries() -> Select[*tuple[Any, ...]]:
    def count(table: type[ProposedChange] | type[Document], status: str) -> ColumnElement[int]:
        mine = select(func.count()).where(table.deal_id == Deal.id, table.status == status)
        return mine.scalar_subquery()

    def owed_to_hubspot(*statuses: str) -> ColumnElement[bool]:
        key = func.concat("deal:", cast(Deal.id, String))
        return exists().where(OutboxEvent.aggregate_key == key, OutboxEvent.status.in_(statuses))

    last_contact = select(func.max(Interaction.occurred_at)).where(Interaction.deal_id == Deal.id)
    return (
        select(
            Deal.id,
            Deal.owner_id,
            Deal.name,
            Account.name.label("account"),
            Account.employee_count.label("employees"),
            Account.country,
            User.name.label("owner"),
            Deal.stage,
            Deal.amount_cents,
            (count(ProposedChange, "pending") + count(Document, "draft")).label("waiting"),
            case(
                (owed_to_hubspot("dead"), "stuck"),
                (owed_to_hubspot("pending", "in_flight"), "on_its_way"),
                (Deal.hubspot_deal_id.is_(None), "not_there"),
                else_="up_to_date",
            ).label("hubspot"),
            Deal.hubspot_deal_id,
            last_contact.scalar_subquery().label("last_contact"),
        )
        .join(Account, Account.id == Deal.account_id)
        .outerjoin(User, User.id == Deal.owner_id)
    )


def _summary(row: RowMapping, by: Reviewer) -> DealSummary:
    return DealSummary.model_validate({**row, "you_may_decide": by.may_decide(row["owner_id"])})


async def list_deals(
    session: AsyncSession, by: Reviewer, *, limit: int, offset: int = 0
) -> list[DealSummary]:
    """First this person's own deals that wait for a decision, then the others that do, then the
    rest. Among each, the latest contact first."""
    deals = _summaries().subquery()
    waits = deals.c.waiting > 0
    rows = await session.execute(
        select(deals)
        .order_by(
            and_(waits, deals.c.owner_id.is_not_distinct_from(by.user_id)).desc(),
            waits.desc(),
            deals.c.last_contact.desc().nulls_last(),
            deals.c.name,
            deals.c.id,
        )
        .limit(limit)
        .offset(offset)
    )
    return [_summary(row, by) for row in rows.mappings()]


async def load_deal(session: AsyncSession, deal: Deal, by: Reviewer) -> DealDetail:
    summary = (await session.execute(_summaries().where(Deal.id == deal.id))).mappings().one()
    names = await _names(session)
    return DealDetail(
        deal=_summary(summary, by),
        fields={name: spec.to_json(getattr(deal, name)) for name, spec in FIELDS.items()},
        # Before the changes: so a call that is shown as read never comes without its changes.
        conversations=await _conversations(session, deal.id),
        changes=await _changes(session, deal.id, names),
        documents=await _documents(session, deal.id, names),
        history=await _history(session, deal.id, names),
    )


async def _names(session: AsyncSession) -> dict[str, str]:
    """Slack user id or email address -> name. Decisions are recorded under one of the two."""
    names = {}
    for name, email, slack in await session.execute(
        select(User.name, User.email, User.slack_user_id)
    ):
        names[email] = name
        if slack:
            names[slack] = name
    return names


async def _conversations(session: AsyncSession, deal_id: uuid.UUID) -> list[Conversation]:
    """With how the last attempt to read each one went. Two jobs read it: the first asks the
    model and stores its answer, the second turns a usable answer into proposed changes."""
    answer = (
        select(Extraction.id, Extraction.status, Extraction.created_at)
        .where(Extraction.interaction_id == Interaction.id)
        .order_by(Extraction.version.desc())
        .limit(1)
        .lateral("answer")
    )

    def job(kind: str, key: str, value: SQLColumnExpression[uuid.UUID]) -> ColumnElement[bool]:
        named = func.jsonb_extract_path_text(Job.payload, key)
        return and_(Job.kind == kind, named == cast(value, String))

    # We join the jobs without a run that succeeded. The status doesn't tell: an operator may
    # have closed a dead job (see the runbook). One from before the last answer doesn't matter.
    succeeded = exists().where(JobRun.job_id == Job.id, JobRun.outcome == "succeeded")
    at_work = Job.status.in_(("queued", "running"))
    asking = and_(
        job(EXTRACT_INTERACTION, "interaction_id", Interaction.id),
        or_(at_work, Job.finished_at > answer.c.created_at),
    )
    proposing = job(PROPOSE_CHANGES, "extraction_id", answer.c.id)
    reading = case(
        (func.bool_or(at_work), "in_progress"),
        (or_(func.bool_or(~at_work), answer.c.status.is_distinct_from("succeeded")), "failed"),
        else_="done",
    )
    rows = await session.execute(
        select(
            Interaction.id,
            Interaction.kind,
            Interaction.title,
            Interaction.occurred_at,
            reading.label("reading"),
        )
        .select_from(Interaction)
        .outerjoin(answer, true())
        .outerjoin(Job, and_(~succeeded, or_(asking, proposing)))
        .where(Interaction.deal_id == deal_id)
        .group_by(Interaction.id, answer.c.status)
        .order_by(Interaction.occurred_at.desc(), Interaction.id)
    )
    return [Conversation.model_validate(dict(row)) for row in rows.mappings()]


async def _changes(
    session: AsyncSession, deal_id: uuid.UUID, names: dict[str, str]
) -> list[Change]:
    rows = await session.execute(
        select(ProposedChange, Approval, Interaction.id, OutboxEvent.status)
        .join(Extraction, Extraction.id == ProposedChange.extraction_id)
        .join(Interaction, Interaction.id == Extraction.interaction_id)
        .outerjoin(Approval, Approval.proposed_change_id == ProposedChange.id)
        .outerjoin(OutboxEvent, OutboxEvent.proposed_change_id == ProposedChange.id)
        .where(ProposedChange.deal_id == deal_id)
        .order_by(Interaction.occurred_at.desc(), Interaction.id, Extraction.version.desc())
    )
    changes = [
        Change(
            id=change.id,
            conversation_id=conversation_id,
            field=change.field,
            label=FIELDS[change.field].label,
            old_value=change.old_value,
            new_value=change.new_value,
            quote=change.evidence_quote,
            confidence=float(change.confidence),
            risk=change.risk,
            status=change.status,
            decision=approval
            and Decided(
                decision=approval.decision,
                value=approval.final_value,
                by=_who(approval.actor_type, approval.actor_id, names),
                at=approval.decided_at,
            ),
            hubspot=delivery,
        )
        for change, approval, conversation_id, delivery in rows
    ]
    place = {
        conversation: i
        for i, conversation in enumerate(dict.fromkeys(c.conversation_id for c in changes))
    }
    order = list(FIELDS)
    return sorted(changes, key=lambda c: (place[c.conversation_id], order.index(c.field)))


async def _documents(
    session: AsyncSession, deal_id: uuid.UUID, names: dict[str, str]
) -> list[DocumentView]:
    documents = await session.scalars(
        select(Document)
        .where(Document.deal_id == deal_id)
        .order_by(Document.created_at.desc(), Document.id)
    )
    return [
        DocumentView(
            id=d.id,
            kind=d.kind,
            version=d.version,
            status=d.status,
            content=d.content,
            written_by=d.model,
            created_at=d.created_at,
            decided_by=names.get(d.decided_by, d.decided_by) if d.decided_by else None,
            decided_at=d.decided_at,
        )
        for d in documents
    ]


async def _history(
    session: AsyncSession, deal_id: uuid.UUID, names: dict[str, str]
) -> list[HistoryEntry]:
    def about(entity_type: str, ids: Any) -> ColumnElement[bool]:
        return and_(AuditLog.entity_type == entity_type, AuditLog.entity_id.in_(ids))

    rows = await session.scalars(
        select(AuditLog)
        .where(
            AuditLog.action.in_(HISTORY),
            or_(
                about("deal", [deal_id]),
                about(
                    "proposed_change",
                    select(ProposedChange.id).where(ProposedChange.deal_id == deal_id),
                ),
                about("document", select(Document.id).where(Document.deal_id == deal_id)),
            ),
        )
        .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
        .limit(HISTORY_LENGTH)
    )
    return [
        HistoryEntry(
            at=row.occurred_at,
            by=_who(row.actor_type, row.actor_id, names),
            action=row.action,
            field=row.field,
            old_value=row.old_value,
            new_value=row.new_value,
            document=row.context.get("kind") if row.entity_type == "document" else None,
        )
        for row in rows
    ]


def _who(actor_type: str, actor_id: str | None, names: dict[str, str]) -> str:
    if actor_type in ("human_slack", "human_web"):
        return names.get(actor_id or "", actor_id or "Somebody")
    return "Somebody in HubSpot" if actor_type == "human_crm" else "DealPilot"
