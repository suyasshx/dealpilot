"""Job handler: turn a stored raw event into an Interaction matched to an account and deal.

Matching rules (deliberately simple and explainable):
- Prospect domain = the most common email domain among non-internal participants.
- Account = the account with that domain; created if missing.
- Deal = the account's most recently updated open deal; created if missing.
- Contacts are created only from participant email addresses at the account's domain,
  never from names the LLM hears in a transcript.
- No external participant (internal meeting): the interaction is stored unmatched.
"""

import logging
import uuid
from collections import Counter
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db import audit
from dealpilot.db.models import (
    OPEN_DEAL_STAGES,
    Account,
    Contact,
    Deal,
    Interaction,
    RawEvent,
    User,
)
from dealpilot.ingestion.schemas import (
    CallCompleted,
    EmailMessage,
    InteractionDraft,
    Participant,
    call_to_draft,
    email_to_draft,
)
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.queue import enqueue
from dealpilot.worker.types import JobContext, PermanentError

log = logging.getLogger(__name__)


def parse_raw_event(source: str, body: bytes) -> InteractionDraft:
    try:
        if source == "call_recorder":
            return call_to_draft(CallCompleted.model_validate_json(body))
        if source == "email":
            return email_to_draft(EmailMessage.model_validate_json(body))
    except ValidationError as exc:
        # The webhook endpoint validated this already, so this means the schema changed
        # since the event was stored. Retrying won't help.
        raise PermanentError(f"stored {source} payload no longer validates: {exc}") from exc
    raise PermanentError(f"no interaction parser for source {source!r}")


def prospect_domain(participants: tuple[Participant, ...], internal: list[str]) -> str | None:
    domains = [p.domain for p in participants if p.domain not in internal]
    # most_common keeps first-seen order on ties, so the result is deterministic.
    return Counter(domains).most_common(1)[0][0] if domains else None


def account_name_from_domain(domain: str) -> str:
    # "brandt-spedition.example" -> "Brandt Spedition". A placeholder until the CRM has a name.
    return domain.split(".")[0].replace("-", " ").title()


async def _get_or_create_account(session: AsyncSession, domain: str) -> tuple[Account, bool]:
    created_id = (
        await session.execute(
            pg_insert(Account)
            .values(id=uuid.uuid4(), name=account_name_from_domain(domain), domain=domain)
            .on_conflict_do_nothing(index_elements=["domain"])
            .returning(Account.id)
        )
    ).scalar_one_or_none()
    # FOR UPDATE: two calls for the same new prospect processed at the same moment would
    # otherwise both see "no open deal" and create two. The row lock serializes them.
    account = (
        await session.execute(select(Account).where(Account.domain == domain).with_for_update())
    ).scalar_one()
    return account, created_id is not None


async def _get_or_create_deal(
    session: AsyncSession, account: Account, internal_emails: list[str]
) -> tuple[Deal, bool]:
    deal = (
        await session.execute(
            select(Deal)
            .where(Deal.account_id == account.id, Deal.stage.in_(OPEN_DEAL_STAGES))
            .order_by(Deal.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if deal is not None:
        return deal, False

    owner_id = (
        await session.execute(select(User.id).where(User.email.in_(internal_emails)).limit(1))
    ).scalar_one_or_none()
    deal = Deal(account_id=account.id, owner_id=owner_id, name=f"{account.name} - New business")
    session.add(deal)
    await session.flush()  # assigns server defaults (stage, row_version) and makes it queryable
    return deal, True


async def _add_contacts(session: AsyncSession, account: Account, people: list[Participant]) -> int:
    added = 0
    for person in people:
        if person.domain != account.domain:
            continue  # e.g. an external consultant from another company
        result = await session.execute(
            pg_insert(Contact)
            .values(
                id=uuid.uuid4(), account_id=account.id, email=person.email, full_name=person.name
            )
            .on_conflict_do_nothing(index_elements=["email"])
            .returning(Contact.id)
        )
        added += result.scalar_one_or_none() is not None
    return added


async def process_raw_event(
    session: AsyncSession, payload: dict[str, Any], ctx: JobContext
) -> None:
    raw = await session.get(RawEvent, uuid.UUID(payload["raw_event_id"]))
    if raw is None:
        raise PermanentError(f"raw event {payload['raw_event_id']} not found")
    draft = parse_raw_event(raw.source, raw.body)

    internal = ctx.settings.internal_email_domains
    external = [p for p in draft.participants if p.domain not in internal]
    internal_emails = [p.email for p in draft.participants if p.domain in internal]

    account: Account | None = None
    deal: Deal | None = None
    domain = prospect_domain(draft.participants, internal)
    if domain is not None:
        account, account_created = await _get_or_create_account(session, domain)
        deal, deal_created = await _get_or_create_deal(session, account, internal_emails)
        if account_created:
            audit.record(
                session,
                actor_type="system",
                action="account.created",
                entity_type="account",
                entity_id=account.id,
                new={"domain": domain},
            )
        if deal_created:
            audit.record(
                session,
                actor_type="system",
                action="deal.created",
                entity_type="deal",
                entity_id=deal.id,
                new={"name": deal.name},
            )
        await _add_contacts(session, account, external)

    interaction_id = (
        await session.execute(
            pg_insert(Interaction)
            .values(
                id=uuid.uuid4(),
                raw_event_id=raw.id,
                account_id=account.id if account else None,
                deal_id=deal.id if deal else None,
                kind=draft.kind,
                source_ref=draft.source_ref,
                title=draft.title,
                occurred_at=draft.occurred_at,
                participants=[
                    {"name": p.name, "email": p.email, "internal": p.domain in internal}
                    for p in draft.participants
                ],
                content=draft.content,
            )
            # Second dedupe layer: the same call re-sent under a new idempotency key.
            .on_conflict_do_nothing(index_elements=["kind", "source_ref"])
            .returning(Interaction.id)
        )
    ).scalar_one_or_none()

    if interaction_id is None:
        log.info(
            "interaction already exists, skipping",
            extra={"kind": draft.kind, "source_ref": draft.source_ref},
        )
        return

    audit.record(
        session,
        actor_type="system",
        action="interaction.created" if deal else "interaction.unmatched",
        entity_type="interaction",
        entity_id=interaction_id,
        context={"raw_event_id": str(raw.id), "deal_id": str(deal.id) if deal else None},
    )
    log.info(
        "interaction created",
        extra={
            "interaction_id": str(interaction_id),
            "deal_id": str(deal.id) if deal else None,
        },
    )

    # Extraction only makes sense for a deal: an internal meeting has nothing to update.
    if deal is not None:
        await enqueue(
            session,
            kind=EXTRACT_INTERACTION,
            payload={"interaction_id": str(interaction_id)},
            correlation_id=ctx.correlation_id,
            max_attempts=ctx.settings.job_max_attempts,
            dedupe_key=f"{EXTRACT_INTERACTION}:{interaction_id}:initial",
        )
