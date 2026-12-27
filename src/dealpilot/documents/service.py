"""Draft proposals, and record decisions about proposals and follow-up emails.

Approving a proposal freezes it and sets the deal's amount, in ONE transaction with the audit
entry and the outbox event for HubSpot: the same path every approved change takes. Approving
an email only marks it ready; DealPilot never sends anything.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from sqlalchemy import Exists, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.service import ActorType, human_crm_edit_since, lock_deal, write_field
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var, new_correlation_id
from dealpilot.db import audit
from dealpilot.db.models import Account, Deal, Document, Extraction, Interaction, User
from dealpilot.documents.content import EmailContent, Person, ProposalContent
from dealpilot.documents.pdf import render_proposal, unprintable
from dealpilot.pricing.calculator import PriceRequest, PricingError, calculate
from dealpilot.pricing.price_list import PriceList, load_price_list
from dealpilot.worker.kinds import NOTIFY_DOCUMENT, REFRESH_DOCUMENT
from dealpilot.worker.queue import enqueue

Outcome = Literal[
    "approved", "edited", "rejected", "already_decided", "not_found", "needs_admin", "outdated"
]


class DraftError(Exception):
    """This document can't be drafted. The message is meant for the rep."""


@dataclass(frozen=True)
class DocumentDecision:
    outcome: Outcome
    document: Document | None


def customers_on(interaction: Interaction, account: Account) -> list[Person]:
    """The people on the call who work for the customer. A consultant or a partner who joined
    gets nothing automatically."""
    return [
        Person(name=p.get("name") or "", email=p["email"])
        for p in interaction.participants
        if account.domain and p["email"].lower().endswith(f"@{account.domain}")
    ]


def newer_call(call: Interaction) -> Exists:
    """Has the customer talked to us again since? Then a follow-up to this call only confuses."""
    return exists().where(
        Interaction.deal_id == call.deal_id,
        Interaction.kind == "call",
        Interaction.occurred_at > call.occurred_at,
    )


async def seller_of(session: AsyncSession, deal: Deal) -> Person:
    owner = await session.get(User, deal.owner_id) if deal.owner_id else None
    if owner is None:
        raise DraftError("the deal has no owner, so there is nobody to sign")
    return Person(name=owner.name, email=owner.email)


async def next_version(session: AsyncSession, deal_id: uuid.UUID, kind: str) -> int:
    """The deal must be locked, so two drafts can't get the same number."""
    latest = await session.scalar(
        select(func.max(Document.version)).where(Document.deal_id == deal_id, Document.kind == kind)
    )
    return (latest or 0) + 1


async def draft_proposal(
    session: AsyncSession,
    deal_id: uuid.UUID,
    *,
    settings: Settings,
    actor_type: ActorType,
    actor_id: str,
    today: date,
    years: int = 1,
    include_audit: bool = False,
    discount_percent: int = 0,
) -> Document:
    """Price the deal as it is now and render the PDF. Replaces a proposal still open."""
    deal = await lock_deal(session, deal_id)
    version = await next_version(session, deal.id, "proposal")
    content = await _compose(
        session,
        deal,
        prices=load_price_list(),
        reference=f"{deal.id.hex[:8].upper()}-{version}",
        issued_on=today,
        years=years,
        include_audit=include_audit,
        discount_percent=discount_percent,
    )
    reader = content.prepared_for.name if content.prepared_for else ""
    if missing := unprintable(f"{content.customer}{content.prepared_by.name}{reader}"):
        raise DraftError(f"the PDF font has no letter for: {' '.join(missing)}")

    open_draft = await session.scalar(
        select(Document)
        .where(Document.deal_id == deal.id, Document.kind == "proposal", Document.status == "draft")
        .with_for_update()
    )
    if open_draft is not None:
        open_draft.status = "superseded"
        await session.flush()  # before the insert: only one open proposal per deal is allowed
        await tell_slack(session, REFRESH_DOCUMENT, open_draft.id, settings)
    pdf = render_proposal(content)
    document = Document(
        deal_id=deal.id,
        kind="proposal",
        version=version,
        content=content.model_dump(mode="json"),
        pdf=pdf,
        pdf_sha256=hashlib.sha256(pdf).hexdigest(),
        created_by=actor_id,
    )
    session.add(document)
    await session.flush()
    total = content.quote.total_cents
    _audit(session, document, actor_type, actor_id, "document.drafted", total_cents=total)
    await tell_slack(session, NOTIFY_DOCUMENT, document.id, settings)
    return document


async def _compose(
    session: AsyncSession,
    deal: Deal,
    *,
    prices: PriceList,
    reference: str,
    issued_on: date,
    years: int,
    include_audit: bool,
    discount_percent: int,
) -> ProposalContent:
    """What a proposal for this deal says, from the deal as it is now."""
    account = await session.get(Account, deal.account_id, populate_existing=True)
    assert account is not None
    seller = await seller_of(session, deal)
    request = {
        "employees": account.employee_count,
        "frameworks": deal.frameworks,
        "years": years,
        "include_audit": include_audit,
        "discount_percent": discount_percent,
    }
    try:
        quote = calculate(PriceRequest.model_validate(request), prices)
    except PricingError as exc:
        raise DraftError(str(exc)) from exc
    last_talk = await session.scalar(
        select(Interaction)
        .where(Interaction.deal_id == deal.id)
        .order_by(Interaction.occurred_at.desc())
        .limit(1)
    )
    customers = customers_on(last_talk, account) if last_talk is not None else []
    return ProposalContent(
        reference=reference,
        customer=account.name,
        prepared_for=next((p for p in customers if p.name), None),
        prepared_by=seller,
        needed_by=deal.compelling_event_date,
        issued_on=issued_on,
        valid_until=issued_on + timedelta(days=prices.proposal_valid_days),
        quote=quote,
    )


async def tell_slack(
    session: AsyncSession, kind: str, document_id: uuid.UUID, settings: Settings
) -> None:
    """Queue the job that posts (notify) or re-renders (refresh) a document's message."""
    await enqueue(
        session,
        kind=kind,
        payload={"document_id": str(document_id)},
        correlation_id=correlation_id_var.get() or new_correlation_id(),
        max_attempts=settings.job_max_attempts,
    )


async def decide_document(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    decision: Literal["approve", "edit", "reject"],
    actor_type: ActorType,
    actor_id: str,
    is_admin: bool,
    today: date,
    edited: tuple[str, str] | None = None,
    raw_event_id: uuid.UUID | None = None,
) -> DocumentDecision:
    """Safe to call twice: the second call returns already_decided and changes nothing.
    edited: the subject and body a rep typed, for an email approved with changes."""
    deal_id = await session.scalar(select(Document.deal_id).where(Document.id == document_id))
    if deal_id is None:
        return DocumentDecision("not_found", None)
    deal = await lock_deal(session, deal_id)
    document = (
        await session.execute(
            select(Document)
            .where(Document.id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if document.status != "draft":
        return DocumentDecision("already_decided", document)
    event = {"raw_event_id": str(raw_event_id)} if raw_event_id else {}

    def record(action: str, **context: object) -> None:
        _audit(session, document, actor_type, actor_id, action, **event, **context)

    if decision == "reject":
        _decided(document, "rejected", actor_id)
        record("document.rejected")
        return DocumentDecision("rejected", document)

    if why := await _outdated(session, deal, document, today):
        document.status = "superseded"
        record("document.outdated", reason=why)
        return DocumentDecision("outdated", document)
    if document.kind == "proposal":
        content = ProposalContent.model_validate(document.content)
        if content.quote.needs_admin and not is_admin:
            record("document.decision_refused")
            return DocumentDecision("needs_admin", document)
        await write_field(
            session,
            deal,
            "amount_cents",
            content.quote.total_cents,
            actor_type=actor_type,
            actor_id=actor_id,
            context={"document_id": str(document.id), "reference": content.reference},
        )
    elif decision == "edit":
        assert edited is not None
        subject, body = edited
        changed = {**document.content, "subject": subject, "body": body}
        document.content = EmailContent.model_validate(changed).model_dump(mode="json")
    _decided(document, "approved", actor_id)
    record("document.approved", edited=decision == "edit")
    await session.flush()
    return DocumentDecision("edited" if decision == "edit" else "approved", document)


async def _outdated(
    session: AsyncSession, deal: Deal, document: Document, today: date
) -> str | None:
    """Why nobody should approve this any more, if there is a reason. For an email: a newer
    call. For a proposal: it would come out differently now. Prices are compared on its own
    price list: a newer list doesn't cancel an open offer."""
    if document.kind == "follow_up_email":
        extraction = await session.get(Extraction, document.extraction_id)
        assert extraction is not None
        call = await session.get(Interaction, extraction.interaction_id)
        assert call is not None
        return "there was a newer call" if await session.scalar(select(newer_call(call))) else None

    content = ProposalContent.model_validate(document.content)
    if today > content.valid_until:
        return "it is no longer valid"
    if await human_crm_edit_since(session, deal.id, "amount_cents", document.created_at):
        return "someone changed the amount in HubSpot"
    asked = content.quote.request
    try:
        now = await _compose(
            session,
            deal,
            prices=load_price_list(content.quote.price_list),
            reference=content.reference,
            issued_on=content.issued_on,
            years=asked.years,
            include_audit=asked.include_audit,
            discount_percent=asked.discount_percent,
        )
    except DraftError as exc:
        return str(exc)
    # Who it is addressed to may change with the next call; that doesn't make it wrong.
    changed = [
        name
        for name in ProposalContent.model_fields
        if name != "prepared_for" and getattr(now, name) != getattr(content, name)
    ]
    return f"changed since: {', '.join(changed)}" if changed else None


def _decided(document: Document, status: str, actor_id: str) -> None:
    document.status = status
    document.decided_by = actor_id
    document.decided_at = func.now()


def _audit(
    session: AsyncSession,
    document: Document,
    actor_type: ActorType,
    actor_id: str,
    action: str,
    **context: object,
) -> None:
    audit.record(
        session,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        entity_type="document",
        entity_id=document.id,
        context={"kind": document.kind, "version": document.version, **context},
    )
