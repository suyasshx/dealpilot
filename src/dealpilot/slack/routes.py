"""POST /slack/interactions: Approve / Edit / Reject buttons and the edit modal.

Slack wants an answer within 3 seconds. Decisions are pure database work (decide() writes
the approval, the deal field, the audit entry and the outbox event in one transaction), so
they run inline and the reply is immediate. Updating the Slack message is a Slack API call,
so it is queued (refresh_review) instead.

Order of checks: signature (401) -> parse -> store raw payload once -> authorize the
clicking user (deal owner or admin) -> act.
"""

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from dealpilot.api.deps import get_session, get_settings, get_slack
from dealpilot.changes.fields import FIELDS
from dealpilot.changes.service import decide
from dealpilot.changes.settled import draft_follow_up_if_settled
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.db import audit
from dealpilot.db.models import Deal, Document, ProposedChange
from dealpilot.documents.service import decide_document, tell_slack
from dealpilot.ingestion.service import insert_raw_event
from dealpilot.slack import documents
from dealpilot.slack.blocks import EDIT_ACTION, EDIT_BLOCK, EDIT_CALLBACK, edit_modal
from dealpilot.slack.client import SlackClient, SlackError
from dealpilot.slack.review import approvers
from dealpilot.slack.signatures import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    SlackSignatureError,
    verify,
)
from dealpilot.worker.kinds import REFRESH_DOCUMENT, REFRESH_REVIEW
from dealpilot.worker.queue import enqueue

log = logging.getLogger(__name__)
router = APIRouter(prefix="/slack", tags=["slack"])

MAX_BODY = 1_000_000
NOT_ALLOWED = "Only the deal owner (or a DealPilot admin) can decide these CRM updates."
NOT_DECIDED = {
    ("proposal", "needs_admin"): "This discount is more than a rep can approve. "
    "Ask a DealPilot admin.",
    ("proposal", "outdated"): "The deal has changed since this proposal was drafted, or the offer "
    "has expired. Draft a new one.",
    ("follow_up_email", "outdated"): "There has been a newer call. It gets its own follow-up.",
}

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
SlackDep = Annotated[SlackClient | None, Depends(get_slack)]


def _redacted(payload: dict[str, Any]) -> bytes:
    # Slack payloads carry a legacy verification `token`. raw_events is append-only, so a
    # credential stored there could never be removed: store the payload without it.
    return json.dumps({k: v for k, v in payload.items() if k != "token"}, sort_keys=True).encode()


async def _refresh(session: AsyncSession, extraction_id: uuid.UUID, settings: Settings) -> None:
    await enqueue(
        session,
        kind=REFRESH_REVIEW,
        payload={"extraction_id": str(extraction_id)},
        correlation_id=correlation_id_var.get() or "",
        max_attempts=settings.job_max_attempts,
    )
    await draft_follow_up_if_settled(
        session,
        extraction_id,
        correlation_id=correlation_id_var.get() or "",
        max_attempts=settings.job_max_attempts,
    )


async def _deal_for(session: AsyncSession, change: ProposedChange) -> Deal:
    deal = await session.get(Deal, change.deal_id)
    assert deal is not None
    return deal


def _tell(slack: SlackClient | None, payload: dict[str, Any], text: str) -> Response:
    """200 for Slack, plus a short message only the person who clicked can see. It is sent
    after the response, so after the commit: no lock waits for Slack."""

    async def reply() -> None:
        if slack is not None and payload.get("response_url"):
            try:
                await slack.respond(payload["response_url"], text)
            except (SlackError, httpx.HTTPError):
                log.exception("could not reply to the click")

    return Response(status_code=200, background=BackgroundTask(reply))


def _deny(slack: SlackClient | None, payload: dict[str, Any], user: str) -> Response:
    log.warning("slack decision by non-approver", extra={"slack_user": user})
    return _tell(slack, payload, NOT_ALLOWED)


@router.post("/interactions")
async def interactions(
    request: Request, session: SessionDep, settings: SettingsDep, slack: SlackDep
) -> Response:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
    secret = settings.slack_signing_secret
    try:
        verify(
            secret=secret.get_secret_value() if secret else None,
            timestamp_header=request.headers.get(TIMESTAMP_HEADER),
            signature_header=request.headers.get(SIGNATURE_HEADER),
            body=body,
            now=int(time.time()),
            tolerance_seconds=settings.slack_timestamp_tolerance_seconds,
        )
    except SlackSignatureError as exc:
        log.warning("slack request rejected: %s", exc)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature") from None

    try:
        payload: dict[str, Any] = json.loads(parse_qs(body.decode())["payload"][0])
    except (KeyError, IndexError, ValueError):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "expected a form field 'payload'"
        ) from None

    # trigger_id is unique per user interaction: the natural idempotency key.
    key = payload.get("trigger_id") or f"{payload.get('type')}:{payload.get('action_ts')}"
    stored = await insert_raw_event(
        session,
        source="slack",
        idempotency_key=str(key),
        body=_redacted(payload),
        headers={},
        correlation_id=correlation_id_var.get() or "",
    )
    if stored.duplicate:
        await session.rollback()
        return Response(status_code=200)

    kind = payload.get("type")
    if kind == "block_actions":
        response = await _block_action(session, settings, slack, payload, stored.event_id)
    elif kind == "view_submission":
        response = await _view_submission(session, settings, payload, stored.event_id)
    else:
        response = Response(status_code=200)
    await session.commit()
    return response


async def _block_action(
    session: AsyncSession,
    settings: Settings,
    slack: SlackClient | None,
    payload: dict[str, Any],
    raw_event_id: uuid.UUID,
) -> Response:
    action = payload["actions"][0]
    action_id, value, user = action["action_id"], action["value"], payload["user"]["id"]
    if action_id in (documents.APPROVE, documents.EDIT, documents.REJECT):
        return await _document_action(session, settings, slack, payload, raw_event_id)

    if action_id == "approve_all":
        extraction_id = uuid.UUID(value)
        changes = list(
            (
                await session.execute(
                    select(ProposedChange).where(
                        ProposedChange.extraction_id == extraction_id,
                        ProposedChange.status == "pending",
                    )
                )
            ).scalars()
        )
    else:
        found = await session.get(ProposedChange, uuid.UUID(value))
        changes = [found] if found is not None else []
    if not changes:
        return Response(status_code=200)

    deal = await _deal_for(session, changes[0])
    if user not in await approvers(session, deal, settings):
        audit.record(
            session,
            actor_type="human_slack",
            actor_id=user,
            action="change.decision_refused",
            entity_type="deal",
            entity_id=deal.id,
        )
        return _deny(slack, payload, user)

    if action_id == "edit":
        if slack is not None and changes[0].status == "pending":
            try:
                await slack.open_view(payload["trigger_id"], edit_modal(changes[0]))
            except SlackError:
                log.exception("could not open the edit modal")
        return Response(status_code=200)

    if action_id not in ("approve", "approve_all", "reject"):
        return Response(status_code=200)
    decision: Literal["approve", "reject"] = "reject" if action_id == "reject" else "approve"
    for change in changes:
        result = await decide(
            session,
            change.id,
            decision=decision,
            actor_type="human_slack",
            actor_id=user,
            raw_event_id=raw_event_id,
        )
        log.info("slack decision", extra={"change_id": str(change.id), "outcome": result.outcome})
    await _refresh(session, changes[0].extraction_id, settings)
    return Response(status_code=200)


async def _view_submission(
    session: AsyncSession, settings: Settings, payload: dict[str, Any], raw_event_id: uuid.UUID
) -> Response:
    view = payload["view"]
    if view.get("callback_id") == documents.EDIT_CALLBACK:
        return await _document_edit(session, settings, payload, raw_event_id)
    if view.get("callback_id") != EDIT_CALLBACK:
        return Response(status_code=200)
    change = await session.get(ProposedChange, uuid.UUID(view["private_metadata"]))
    if change is None:
        return JSONResponse({"response_action": "clear"})
    user = payload["user"]["id"]

    def error(message: str) -> JSONResponse:
        # Shown under the input field in the modal; the modal stays open.
        return JSONResponse({"response_action": "errors", "errors": {EDIT_BLOCK: message}})

    deal = await _deal_for(session, change)
    if user not in await approvers(session, deal, settings):
        return error(NOT_ALLOWED)
    typed = view["state"]["values"][EDIT_BLOCK][EDIT_ACTION].get("value") or ""
    try:
        value = FIELDS[change.field].parse_input(typed)
    except ValueError as exc:
        return error(str(exc))

    result = await decide(
        session,
        change.id,
        decision="edit",
        actor_type="human_slack",
        actor_id=user,
        edited_value=value,
        raw_event_id=raw_event_id,
    )
    if result.outcome == "already_decided":
        return error("This update was already decided.")
    await _refresh(session, change.extraction_id, settings)
    return JSONResponse({"response_action": "clear"})


# --- follow-up emails and proposals -------------------------------------------------------


async def _document_action(
    session: AsyncSession,
    settings: Settings,
    slack: SlackClient | None,
    payload: dict[str, Any],
    raw_event_id: uuid.UUID,
) -> Response:
    action, user = payload["actions"][0], payload["user"]["id"]
    document = await session.get(Document, uuid.UUID(action["value"]))
    if document is None:
        return Response(status_code=200)
    if not await _may_decide(session, settings, document, user):
        return _deny(slack, payload, user)

    if action["action_id"] == documents.EDIT:
        if slack is not None and document.status == "draft":
            try:
                await slack.open_view(payload["trigger_id"], documents.edit_modal(document))
            except SlackError:
                log.exception("could not open the edit modal")
        return Response(status_code=200)

    result = await decide_document(
        session,
        document.id,
        decision="reject" if action["action_id"] == documents.REJECT else "approve",
        actor_id=user,
        is_admin=user in settings.slack_admin_user_ids,
        today=datetime.now(UTC).date(),
        raw_event_id=raw_event_id,
    )
    log.info("document decision", extra={"document_id": action["value"], "outcome": result.outcome})
    await tell_slack(session, REFRESH_DOCUMENT, document.id, settings)
    if why := NOT_DECIDED.get((document.kind, result.outcome)):
        return _tell(slack, payload, why)
    return Response(status_code=200)


async def _document_edit(
    session: AsyncSession, settings: Settings, payload: dict[str, Any], raw_event_id: uuid.UUID
) -> Response:
    view, user = payload["view"], payload["user"]["id"]
    document = await session.get(Document, uuid.UUID(view["private_metadata"]))
    if document is None or document.kind != "follow_up_email":
        return JSONResponse({"response_action": "clear"})

    def error(block: str, message: str) -> JSONResponse:
        return JSONResponse({"response_action": "errors", "errors": {block: message}})

    if not await _may_decide(session, settings, document, user):
        return error(documents.SUBJECT, NOT_ALLOWED)
    typed = view["state"]["values"]
    subject = (typed[documents.SUBJECT]["input"].get("value") or "").strip()
    body = (typed[documents.BODY]["input"].get("value") or "").strip()
    # A person may write anything here; it only has to be an email.
    if not subject or "\n" in subject or "\r" in subject:
        return error(documents.SUBJECT, "Write a subject, on one line.")
    if not body:
        return error(documents.BODY, "Write the email.")
    result = await decide_document(
        session,
        document.id,
        decision="edit",
        actor_id=user,
        is_admin=user in settings.slack_admin_user_ids,
        today=datetime.now(UTC).date(),
        edited=(subject, body),
        raw_event_id=raw_event_id,
    )
    if result.outcome == "already_decided":
        return error(documents.SUBJECT, "This email was already decided.")
    await tell_slack(session, REFRESH_DOCUMENT, document.id, settings)
    if why := NOT_DECIDED.get((document.kind, result.outcome)):
        return error(documents.SUBJECT, why)
    return JSONResponse({"response_action": "clear"})


async def _may_decide(
    session: AsyncSession, settings: Settings, document: Document, user: str
) -> bool:
    deal = await session.get(Deal, document.deal_id)
    assert deal is not None
    if user in await approvers(session, deal, settings):
        return True
    audit.record(
        session,
        actor_type="human_slack",
        actor_id=user,
        action="document.decision_refused",
        entity_type="document",
        entity_id=document.id,
    )
    return False
