"""The one path for every decision a person makes, wherever they make it.

Check who it is, decide, then queue what follows: the Slack message shows the outcome, and once
a call has no open changes left, its follow-up email is drafted. It all happens in the caller's
transaction. The caller commits, also after a refusal: that goes into the audit log.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.fields import Json
from dealpilot.changes.service import DecisionResult, decide
from dealpilot.changes.settled import draft_follow_up_if_settled
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.core.text import can_be_stored
from dealpilot.db import audit
from dealpilot.db.models import Deal, Document, ProposedChange, User
from dealpilot.documents.service import (
    DocumentDecision,
    decide_document,
    draft_proposal,
    tell_slack,
)
from dealpilot.worker.kinds import REFRESH_DOCUMENT, REFRESH_REVIEW
from dealpilot.worker.queue import enqueue

log = logging.getLogger(__name__)

Decision = Literal["approve", "edit", "reject"]

# What to tell a person whose decision didn't count, wherever they made it.
NOT_ALLOWED = "Only the deal owner (or a DealPilot admin) can decide these CRM updates."
NOT_DECIDED = {
    ("proposal", "needs_admin"): "This discount is more than a rep can approve. "
    "Ask a DealPilot admin.",
    ("proposal", "outdated"): "The deal has changed since this proposal was drafted, or the offer "
    "has expired. Draft a new one.",
    ("follow_up_email", "outdated"): "There has been a newer call. It gets its own follow-up.",
}


@dataclass(frozen=True)
class Reviewer:
    """A person who wants to decide something, and how we know who they are."""

    actor_type: Literal["human_slack", "human_web"]
    actor_id: str  # their Slack user id, or on the web their email address
    user_id: uuid.UUID | None  # None: somebody in Slack who isn't a DealPilot user
    is_admin: bool

    def may_decide(self, owner_id: uuid.UUID | None) -> bool:
        """About a deal of this owner: if it is their own, or if they are an admin."""
        return self.is_admin or (self.user_id is not None and self.user_id == owner_id)


async def from_slack(session: AsyncSession, slack_user_id: str, settings: Settings) -> Reviewer:
    return Reviewer(
        "human_slack",
        slack_user_id,
        await session.scalar(select(User.id).where(User.slack_user_id == slack_user_id)),
        is_admin=slack_user_id in settings.slack_admin_user_ids,
    )


def from_web(user: User, settings: Settings) -> Reviewer:
    """Somebody who is logged in. Admins are the same people as in Slack."""
    is_admin = user.slack_user_id in settings.slack_admin_user_ids
    return Reviewer("human_web", user.email, user.id, is_admin)


async def allowed(
    session: AsyncSession, by: Reviewer, about: Deal | ProposedChange | Document
) -> bool:
    """May this person decide about it? If not, the attempt is recorded."""
    deal = about if isinstance(about, Deal) else await session.get(Deal, about.deal_id)
    assert deal is not None
    if by.may_decide(deal.owner_id):
        return True
    action = {
        Deal: "proposal.draft_refused",
        ProposedChange: "change.decision_refused",
        Document: "document.decision_refused",
    }[type(about)]
    log.warning(action, extra={"actor_id": by.actor_id, "about": str(about.id)})
    is_document = isinstance(about, Document)
    audit.record(
        session,
        actor_type=by.actor_type,
        actor_id=by.actor_id,
        action=action,
        entity_type="document" if is_document else "deal",
        entity_id=about.id if is_document else deal.id,
    )
    return False


async def review_changes(
    session: AsyncSession,
    settings: Settings,
    changes: Sequence[ProposedChange],
    *,
    by: Reviewer,
    decision: Decision,
    edited_value: Json = None,
    raw_event_id: uuid.UUID | None = None,
) -> list[DecisionResult] | None:
    """Decide one or more changes to one deal. None: this person may not."""
    if len({change.deal_id for change in changes}) != 1:
        raise ValueError("one deal at a time: its owner decides, and its row is locked")
    if not await allowed(session, by, changes[0]):
        return None
    results = []
    for change in changes:
        result = await decide(
            session,
            change.id,
            decision=decision,
            actor_type=by.actor_type,
            actor_id=by.actor_id,
            edited_value=edited_value,
            raw_event_id=raw_event_id,
        )
        log.info("change decided", extra={"change_id": str(change.id), "outcome": result.outcome})
        results.append(result)
    for extraction_id in dict.fromkeys(change.extraction_id for change in changes):
        await _after_deciding(session, settings, extraction_id)
    return results


async def _after_deciding(
    session: AsyncSession, settings: Settings, extraction_id: uuid.UUID
) -> None:
    correlation_id = correlation_id_var.get() or ""
    await enqueue(
        session,
        kind=REFRESH_REVIEW,
        payload={"extraction_id": str(extraction_id)},
        correlation_id=correlation_id,
        max_attempts=settings.job_max_attempts,
    )
    await draft_follow_up_if_settled(
        session,
        extraction_id,
        correlation_id=correlation_id,
        max_attempts=settings.job_max_attempts,
    )


async def review_document(
    session: AsyncSession,
    settings: Settings,
    document: Document,
    *,
    by: Reviewer,
    decision: Decision,
    edited: tuple[str, str] | None = None,
    raw_event_id: uuid.UUID | None = None,
) -> DocumentDecision | None:
    """Decide a follow-up email or a proposal. None: this person may not. edited: the subject
    and the text somebody typed, checked with email_problems()."""
    if not await allowed(session, by, document):
        return None
    result = await decide_document(
        session,
        document.id,
        decision=decision,
        actor_type=by.actor_type,
        actor_id=by.actor_id,
        is_admin=by.is_admin,
        today=datetime.now(UTC).date(),
        edited=edited,
        raw_event_id=raw_event_id,
    )
    log.info("document decided", extra={"document_id": str(document.id), "outcome": result.outcome})
    await tell_slack(session, REFRESH_DOCUMENT, document.id, settings)
    return result


async def new_proposal(
    session: AsyncSession,
    settings: Settings,
    deal: Deal,
    *,
    by: Reviewer,
    years: int,
    include_audit: bool,
    discount_percent: int,
) -> Document | None:
    """Draft a proposal. None: this person may not. DraftError: the deal can't be priced."""
    if not await allowed(session, by, deal):
        return None
    return await draft_proposal(
        session,
        deal.id,
        settings=settings,
        actor_type=by.actor_type,
        actor_id=by.actor_id,
        today=datetime.now(UTC).date(),
        years=years,
        include_audit=include_audit,
        discount_percent=discount_percent,
    )


def email_problems(subject: str, body: str) -> dict[str, str]:
    """What is wrong with an email somebody typed. A person may write anything; it only has to
    be an email."""
    problems = {}
    # splitlines() as in Python's email library, which refuses a header with any line break it
    # knows, U+2028 included. An approved email is final, so that must not come out later.
    if len(subject.splitlines()) != 1 or not can_be_stored(subject):
        problems["subject"] = "Write a subject, on one line."
    if not body:
        problems["body"] = "Write the email."
    elif not can_be_stored(body):
        problems["body"] = "This contains a character that isn't text. Type it again."
    return problems
