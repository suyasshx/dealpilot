"""The Slack message that asks a rep to decide a follow-up email or a proposal, and the jobs
that post and refresh it. Re-rendered from the database after every decision."""

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.core.money import euros
from dealpilot.db.models import Deal, Document
from dealpilot.documents.content import EmailContent, ProposalContent, day
from dealpilot.slack.blocks import escape, person
from dealpilot.slack.client import SlackClient, SlackError
from dealpilot.slack.review import raise_for_job, recipient_for
from dealpilot.worker.kinds import REFRESH_DOCUMENT
from dealpilot.worker.queue import enqueue
from dealpilot.worker.types import Handler, JobContext

log = logging.getLogger(__name__)

APPROVE, EDIT, REJECT = "doc_approve", "doc_edit", "doc_reject"
EDIT_CALLBACK = "edit_document"
SUBJECT, BODY = "subject", "body"  # block ids in the edit modal; both inputs are "input"


def _text(markdown: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": markdown[:3000]}}


def _note(markdown: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": markdown}]}


def _button(action_id: str, label: str, document: Document, style: str | None) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "action_id": action_id,
        "value": str(document.id),
        "text": {"type": "plain_text", "text": label},
    }
    return button | ({"style": style} if style else {})


def title_of(document: Document, deal: Deal) -> str:
    what = "Follow-up email" if document.kind == "follow_up_email" else "Proposal"
    return f"{what} for {deal.name}"


def _email(document: Document) -> list[dict[str, Any]]:
    email = EmailContent.model_validate(document.content)
    to = ", ".join(p.name or p.email for p in email.to)
    author = f"Written by {document.model}" if document.model else "Written without a model"
    return [
        _note(f"{escape(author)} from the facts you approved. DealPilot does not send it."),
        _text(f"*To:* {escape(to)}\n*Subject:* {escape(email.subject)}"),
        _text(escape(email.body)),
    ]


def _proposal(document: Document) -> list[dict[str, Any]]:
    content = ProposalContent.model_validate(document.content)
    quote = content.quote
    rows = [
        f"{escape(line.label)}: {euros(line.cents)}{' a year' if line.yearly else ''}"
        for line in quote.lines
    ]
    blocks = [
        _note(
            f"{content.reference}, price list {quote.price_list}, valid until "
            f"{day(content.valid_until)}. PDF: `dealpilot proposal export {str(document.id)[:8]}`"
        ),
        _text("\n".join(rows)),
        _text(f"*Total: {euros(quote.total_cents)}* over {quote.request.years} year(s), net"),
    ]
    if quote.needs_admin:
        percent = quote.request.discount_percent
        blocks.append(_note(f":lock: The {percent}% discount needs an admin's approval."))
    return blocks


def document_blocks(document: Document, deal: Deal) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title_of(document, deal)[:150]},
        },
        *(_email(document) if document.kind == "follow_up_email" else _proposal(document)),
    ]
    if document.status == "draft":
        buttons = [_button(APPROVE, "Approve", document, "primary")]
        if document.kind == "follow_up_email":
            buttons.append(_button(EDIT, "Edit", document, None))
        buttons.append(_button(REJECT, "Reject", document, "danger"))
        blocks.append(
            {"type": "actions", "block_id": f"document:{document.id}", "elements": buttons}
        )
    else:
        since = "Draft a new one." if document.kind == "proposal" else "There was a newer call."
        by = person(document.decided_by or "")
        outcome = {
            "approved": f":white_check_mark: Approved by {by}",
            "rejected": f":x: Rejected by {by}",
            "superseded": f":arrows_counterclockwise: Out of date. {since}",
        }[document.status]
        blocks.append(_note(outcome))
    return blocks


def edit_modal(document: Document) -> dict[str, Any]:
    email = EmailContent.model_validate(document.content)

    def field(block_id: str, label: str, value: str, *, lines: bool) -> dict[str, Any]:
        return {
            "type": "input",
            "block_id": block_id,
            "label": {"type": "plain_text", "text": label},
            "element": {
                "type": "plain_text_input",
                "action_id": "input",
                "multiline": lines,
                "initial_value": value[:3000],
            },
        }

    return {
        "type": "modal",
        "callback_id": EDIT_CALLBACK,
        "private_metadata": str(document.id),
        "title": {"type": "plain_text", "text": "Edit follow-up email"},
        "submit": {"type": "plain_text", "text": "Approve"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            field(SUBJECT, "Subject", email.subject, lines=False),
            field(BODY, "Email", email.body, lines=True),
        ],
    }


def _needs_admin(document: Document) -> bool:
    return ProposalContent.model_validate(document.content).quote.needs_admin


def make_document_handlers(slack: SlackClient | None) -> tuple[Handler, Handler]:
    async def notify_document(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        document = await session.get(Document, uuid.UUID(payload["document_id"]))
        if document is None or document.status != "draft" or document.slack_ts is not None:
            return  # decided in the meantime, or already posted (job re-run)
        deal = await session.get(Deal, document.deal_id)
        assert deal is not None
        recipient = await recipient_for(session, deal, ctx.settings)
        admins = ctx.settings.slack_admin_user_ids
        if admins and document.kind == "proposal" and _needs_admin(document):
            recipient = admins[0]  # the rep can't approve it, so it would be lost on them
        if slack is None or recipient is None:
            log.warning(
                "document not sent to Slack (no bot token or no recipient); "
                "decide with `dealpilot email` or `dealpilot proposal`",
                extra={"document_id": str(document.id), "title": title_of(document, deal)},
            )
            return
        try:
            document.slack_channel, document.slack_ts = await slack.post_message(
                recipient, title_of(document, deal), document_blocks(document, deal)
            )
        except SlackError as exc:
            raise_for_job(exc)
        # Decided while we were posting? Then that refresh found no message yet. This one will.
        await enqueue(
            session,
            kind=REFRESH_DOCUMENT,
            payload={"document_id": str(document.id)},
            correlation_id=ctx.correlation_id,
            max_attempts=ctx.settings.job_max_attempts,
        )

    async def refresh_document(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        document = await session.get(Document, uuid.UUID(payload["document_id"]))
        if slack is None or document is None or not (document.slack_channel and document.slack_ts):
            return
        deal = await session.get(Deal, document.deal_id)
        assert deal is not None
        try:
            await slack.update_message(
                document.slack_channel,
                document.slack_ts,
                title_of(document, deal),
                document_blocks(document, deal),
            )
        except SlackError as exc:
            raise_for_job(exc)

    return notify_document, refresh_document
