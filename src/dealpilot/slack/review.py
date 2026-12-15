"""Jobs that post and refresh the Slack review message for one extraction."""

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.fields import FIELDS
from dealpilot.core.config import Settings
from dealpilot.db.models import (
    Approval,
    Deal,
    Extraction,
    Interaction,
    ProposedChange,
    ReviewMessage,
    User,
)
from dealpilot.slack.blocks import review_blocks, summary_text
from dealpilot.slack.client import SlackClient, SlackError
from dealpilot.worker.types import Handler, JobContext, PermanentError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Review:
    deal: Deal
    interaction: Interaction
    extraction: Extraction
    changes: list[tuple[ProposedChange, Approval | None]]

    def blocks(self) -> list[dict[str, Any]]:
        return review_blocks(self.deal, self.interaction, self.extraction, self.changes)

    def text(self) -> str:
        return summary_text(self.deal, self.changes)


async def load_review(session: AsyncSession, extraction_id: uuid.UUID) -> Review | None:
    extraction = await session.get(Extraction, extraction_id)
    if extraction is None:
        return None
    interaction = await session.get(Interaction, extraction.interaction_id)
    if interaction is None or interaction.deal_id is None:
        return None
    deal = await session.get(Deal, interaction.deal_id)
    assert deal is not None
    rows = await session.execute(
        select(ProposedChange, Approval)
        .outerjoin(Approval, Approval.proposed_change_id == ProposedChange.id)
        .where(ProposedChange.extraction_id == extraction_id)
    )
    order = list(FIELDS)
    changes: list[tuple[ProposedChange, Approval | None]] = sorted(
        ((c, a) for c, a in rows), key=lambda ca: order.index(ca[0].field)
    )
    return Review(deal, interaction, extraction, changes)


async def approvers(session: AsyncSession, deal: Deal, settings: Settings) -> set[str]:
    """Slack user ids allowed to decide this deal's changes: its owner, plus admins."""
    allowed = set(settings.slack_admin_user_ids)
    if deal.owner_id is not None:
        owner = await session.get(User, deal.owner_id)
        if owner is not None and owner.slack_user_id:
            allowed.add(owner.slack_user_id)
    return allowed


async def recipient_for(session: AsyncSession, deal: Deal, settings: Settings) -> str | None:
    if deal.owner_id is not None:
        owner = await session.get(User, deal.owner_id)
        if owner is not None and owner.slack_user_id:
            return owner.slack_user_id  # posting to a user id sends a DM from the app
    return settings.slack_default_channel


def raise_for_job(exc: SlackError) -> None:
    if exc.permanent:
        raise PermanentError(str(exc)) from exc
    raise exc  # rate limit / transient: the job retries with backoff


def make_review_handlers(slack: SlackClient | None) -> tuple[Handler, Handler]:
    async def notify_review(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        review = await load_review(session, uuid.UUID(payload["extraction_id"]))
        if review is None or not review.changes:
            return
        existing = await session.scalar(
            select(ReviewMessage).where(ReviewMessage.extraction_id == review.extraction.id)
        )
        if existing is not None:
            return  # already sent (job re-run)
        recipient = await recipient_for(session, review.deal, ctx.settings)
        if slack is None or recipient is None:
            log.warning(
                "review not sent to Slack (no bot token or no recipient); "
                "decide with `dealpilot review`",
                extra={"extraction_id": str(review.extraction.id), "text": review.text()},
            )
            return
        try:
            channel, ts = await slack.post_message(recipient, review.text(), review.blocks())
        except SlackError as exc:
            raise_for_job(exc)
        session.add(
            ReviewMessage(
                extraction_id=review.extraction.id, deal_id=review.deal.id, channel=channel, ts=ts
            )
        )
        log.info("review posted to Slack", extra={"channel": channel, "ts": ts})

    async def refresh_review(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        extraction_id = uuid.UUID(payload["extraction_id"])
        message = await session.scalar(
            select(ReviewMessage).where(ReviewMessage.extraction_id == extraction_id)
        )
        review = await load_review(session, extraction_id)
        if slack is None or message is None or review is None:
            return
        try:
            await slack.update_message(message.channel, message.ts, review.text(), review.blocks())
        except SlackError as exc:
            raise_for_job(exc)

    return notify_review, refresh_review
