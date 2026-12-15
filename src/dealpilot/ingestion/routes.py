"""POST /webhooks/calls and /webhooks/emails.

Order of checks matters:
  1. size limit        413   (before reading an unbounded body into memory)
  2. signature         401   (before parsing: unauthenticated callers never reach our parser)
  3. idempotency key   400
  4. payload schema    422   (signed but malformed: a sender bug, they should fix and resend)
  5. store + enqueue   202   (duplicates also get 202, with duplicate=true)
The handler does no processing itself, so it answers in milliseconds.
"""

import logging
import time
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.api.deps import get_session, get_settings
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.ingestion.schemas import CallCompleted, EmailMessage
from dealpilot.ingestion.service import IdempotencyKeyReused, store_event
from dealpilot.ingestion.signatures import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    SignatureError,
    verify,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

IDEMPOTENCY_HEADER = "Idempotency-Key"
# Only these request headers are kept with the raw event (never cookies/authorization).
STORED_HEADERS = (
    "content-type",
    "user-agent",
    TIMESTAMP_HEADER.lower(),
    SIGNATURE_HEADER.lower(),
    IDEMPOTENCY_HEADER.lower(),
    "x-correlation-id",
)


class WebhookAccepted(BaseModel):
    event_id: str
    duplicate: bool
    correlation_id: str


@dataclass(frozen=True)
class _Source:
    name: str  # raw_events.source
    payload_model: type[BaseModel]
    secrets_attr: str  # which Settings field holds this source's secrets


CALLS = _Source(
    name="call_recorder", payload_model=CallCompleted, secrets_attr="calls_webhook_secrets"
)
EMAILS = _Source(name="email", payload_model=EmailMessage, secrets_attr="emails_webhook_secrets")


async def read_body(request: Request, limit: int) -> bytes:
    """The request body, refusing (413) anything over `limit` bytes before it is all read."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
    chunks, size = [], 0
    async for chunk in request.stream():  # Content-Length can lie; count what really arrives
        size += len(chunk)
        if size > limit:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _ingest(
    source: _Source, request: Request, session: AsyncSession, settings: Settings
) -> WebhookAccepted:
    body = await read_body(request, settings.webhook_max_body_bytes)

    secrets = [s.get_secret_value() for s in getattr(settings, source.secrets_attr)]
    if not secrets:
        log.error("webhook secret not configured", extra={"source": source.name})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook receiver not configured")
    try:
        verify(
            secrets=secrets,
            timestamp_header=request.headers.get(TIMESTAMP_HEADER),
            signature_header=request.headers.get(SIGNATURE_HEADER),
            body=body,
            now=int(time.time()),
            tolerance_seconds=settings.webhook_tolerance_seconds,
        )
    except SignatureError as exc:
        # The reason goes to our logs only; the caller learns nothing that helps forge one.
        log.warning("webhook rejected: %s", exc, extra={"source": source.name})
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature") from None

    key = request.headers.get(IDEMPOTENCY_HEADER, "").strip()
    if not 1 <= len(key) <= 200:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{IDEMPOTENCY_HEADER} header required")

    try:
        source.payload_model.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            exc.errors(include_input=False, include_url=False),
        ) from None

    correlation_id = correlation_id_var.get() or ""
    try:
        result = await store_event(
            session,
            source=source.name,
            idempotency_key=key,
            body=body,
            headers={k: v for k, v in request.headers.items() if k.lower() in STORED_HEADERS},
            correlation_id=correlation_id,
            max_attempts=settings.job_max_attempts,
        )
    except IdempotencyKeyReused:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "idempotency key already used with a different body"
        ) from None

    log.info(
        "webhook accepted",
        extra={
            "source": source.name,
            "event_id": str(result.event_id),
            "duplicate": result.duplicate,
        },
    )
    return WebhookAccepted(
        event_id=str(result.event_id), duplicate=result.duplicate, correlation_id=correlation_id
    )


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post("/calls", status_code=status.HTTP_202_ACCEPTED)
async def receive_call(
    request: Request, session: SessionDep, settings: SettingsDep
) -> WebhookAccepted:
    return await _ingest(CALLS, request, session, settings)


@router.post("/emails", status_code=status.HTTP_202_ACCEPTED)
async def receive_email(
    request: Request, session: SessionDep, settings: SettingsDep
) -> WebhookAccepted:
    return await _ingest(EMAILS, request, session, settings)
