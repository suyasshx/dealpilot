"""POST /slack/interactions: Approve / Edit / Reject buttons and the edit modal.

Slack wants an answer within 3 seconds. Decisions are pure database work (decide() writes
the approval, the deal field, the audit entry and the outbox event in one transaction), so
they run inline and the reply is immediate. Updating the Slack message is a Slack API call,
so it is queued (refresh_review) instead.

Order of checks: signature (401) -> parse -> store raw payload once. Whether this person may
decide, and the decision itself, is review/service.py: the same for every way to decide.
"""

import json
import logging
import time
import uuid
from typing import Annotated, Any
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from dealpilot.api.deps import get_session, get_settings, get_slack
from dealpilot.changes.fields import FIELDS
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.db.models import Document, ProposedChange
from dealpilot.ingestion.service import insert_raw_event
from dealpilot.review.service import (
    NOT_ALLOWED,
    NOT_DECIDED,
    Reviewer,
    allowed,
    email_problems,
    from_slack,
    review_changes,
    review_document,
)
from dealpilot.slack import documents
from dealpilot.slack.blocks import EDIT_ACTION, EDIT_BLOCK, EDIT_CALLBACK, edit_modal
from dealpilot.slack.client import SlackClient, SlackError
from dealpilot.slack.signatures import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    SlackSignatureError,
    verify,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/slack", tags=["slack"])

MAX_BODY = 1_000_000

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
SlackDep = Annotated[SlackClient | None, Depends(get_slack)]


def _redacted(payload: dict[str, Any]) -> bytes:
    # Slack payloads carry a legacy verification `token`. raw_events is append-only, so a
    # credential stored there could never be removed: store the payload without it.
    return json.dumps({k: v for k, v in payload.items() if k != "token"}, sort_keys=True).encode()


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
    action_id, value = action["action_id"], action["value"]
    by = await from_slack(session, payload["user"]["id"], settings)
    if action_id in (documents.APPROVE, documents.EDIT, documents.REJECT):
        return await _document_action(session, settings, slack, payload, by, raw_event_id)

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

    if action_id == "edit":
        if not await allowed(session, by, changes[0]):
            return _tell(slack, payload, NOT_ALLOWED)
        if slack is not None and changes[0].status == "pending":
            try:
                await slack.open_view(payload["trigger_id"], edit_modal(changes[0]))
            except SlackError:
                log.exception("could not open the edit modal")
        return Response(status_code=200)

    if action_id not in ("approve", "approve_all", "reject"):
        return Response(status_code=200)
    results = await review_changes(
        session,
        settings,
        changes,
        by=by,
        decision="reject" if action_id == "reject" else "approve",
        raw_event_id=raw_event_id,
    )
    return _tell(slack, payload, NOT_ALLOWED) if results is None else Response(status_code=200)


async def _view_submission(
    session: AsyncSession, settings: Settings, payload: dict[str, Any], raw_event_id: uuid.UUID
) -> Response:
    view = payload["view"]
    by = await from_slack(session, payload["user"]["id"], settings)
    if view.get("callback_id") == documents.EDIT_CALLBACK:
        return await _document_edit(session, settings, view, by, raw_event_id)
    if view.get("callback_id") != EDIT_CALLBACK:
        return Response(status_code=200)
    change = await session.get(ProposedChange, uuid.UUID(view["private_metadata"]))
    if change is None:
        return JSONResponse({"response_action": "clear"})
    typed = view["state"]["values"][EDIT_BLOCK][EDIT_ACTION].get("value") or ""
    try:
        value = FIELDS[change.field].parse_input(typed)
    except ValueError as exc:
        return _errors({EDIT_BLOCK: str(exc)})
    results = await review_changes(
        session,
        settings,
        [change],
        by=by,
        decision="edit",
        edited_value=value,
        raw_event_id=raw_event_id,
    )
    if results is None:
        return _errors({EDIT_BLOCK: NOT_ALLOWED})
    if results[0].outcome == "already_decided":
        return _errors({EDIT_BLOCK: "This update was already decided."})
    return JSONResponse({"response_action": "clear"})


def _errors(problems: dict[str, str]) -> JSONResponse:
    """Shown under the inputs of the modal (block id -> message), which stays open."""
    return JSONResponse({"response_action": "errors", "errors": problems})


# --- follow-up emails and proposals -------------------------------------------------------


async def _document_action(
    session: AsyncSession,
    settings: Settings,
    slack: SlackClient | None,
    payload: dict[str, Any],
    by: Reviewer,
    raw_event_id: uuid.UUID,
) -> Response:
    action = payload["actions"][0]
    document = await session.get(Document, uuid.UUID(action["value"]))
    if document is None:
        return Response(status_code=200)

    if action["action_id"] == documents.EDIT:
        if not await allowed(session, by, document):
            return _tell(slack, payload, NOT_ALLOWED)
        if slack is not None and document.status == "draft":
            try:
                await slack.open_view(payload["trigger_id"], documents.edit_modal(document))
            except SlackError:
                log.exception("could not open the edit modal")
        return Response(status_code=200)

    result = await review_document(
        session,
        settings,
        document,
        by=by,
        decision="reject" if action["action_id"] == documents.REJECT else "approve",
        raw_event_id=raw_event_id,
    )
    if result is None:
        return _tell(slack, payload, NOT_ALLOWED)
    if why := NOT_DECIDED.get((document.kind, result.outcome)):
        return _tell(slack, payload, why)
    return Response(status_code=200)


async def _document_edit(
    session: AsyncSession,
    settings: Settings,
    view: dict[str, Any],
    by: Reviewer,
    raw_event_id: uuid.UUID,
) -> Response:
    document = await session.get(Document, uuid.UUID(view["private_metadata"]))
    if document is None or document.kind != "follow_up_email":
        return JSONResponse({"response_action": "clear"})
    typed = view["state"]["values"]
    subject, body = (
        (typed[block]["input"].get("value") or "").strip()
        for block in (documents.SUBJECT, documents.BODY)
    )
    if problems := email_problems(subject, body):
        return _errors(problems)
    result = await review_document(
        session,
        settings,
        document,
        by=by,
        decision="edit",
        edited=(subject, body),
        raw_event_id=raw_event_id,
    )
    if result is None:
        return _errors({documents.SUBJECT: NOT_ALLOWED})
    if result.outcome == "already_decided":
        return _errors({documents.SUBJECT: "This email was already decided."})
    if why := NOT_DECIDED.get((document.kind, result.outcome)):
        return _errors({documents.SUBJECT: why})
    return JSONResponse({"response_action": "clear"})
