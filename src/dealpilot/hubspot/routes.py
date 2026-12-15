"""POST /webhooks/hubspot: HubSpot's CRM webhooks (deal property changes).

Order of checks:
  1. size limit                     413
  2. signature v3 and timestamp     401   (before parsing: unauthenticated input is never read)
  3. a JSON array of events         400
  4. store each event once and queue its processing, in one transaction   200
HubSpot gives up on a request after 5 seconds and retries, so the endpoint only stores; the
worker does the rest (hubspot/inbound.py). Duplicates also get 200: HubSpot treats any other
answer as a failure and would keep retrying.
"""

import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.api.deps import get_session, get_settings
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.hubspot.events import parse_batch
from dealpilot.hubspot.signatures import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    HubSpotSignatureError,
    verify,
)
from dealpilot.ingestion.routes import read_body
from dealpilot.ingestion.service import IdempotencyKeyReused, insert_raw_event
from dealpilot.worker.kinds import PROCESS_HUBSPOT_EVENT
from dealpilot.worker.queue import enqueue

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

STORED_HEADERS = ("content-type", "user-agent", TIMESTAMP_HEADER.lower())

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


class HubSpotAccepted(BaseModel):
    stored: int
    duplicates: int
    correlation_id: str


@router.post("/hubspot")
async def receive_hubspot(
    request: Request, session: SessionDep, settings: SettingsDep
) -> HubSpotAccepted:
    body = await read_body(request, settings.webhook_max_body_bytes)

    secrets = [s.get_secret_value() for s in settings.hubspot_client_secrets]
    if not secrets or not settings.hubspot_webhook_url:
        log.error("HubSpot webhooks not configured (HUBSPOT_CLIENT_SECRETS, HUBSPOT_WEBHOOK_URL)")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook receiver not configured")
    # The URL HubSpot signed: the public one it was given, plus this request's query string.
    uri = settings.hubspot_webhook_url.partition("?")[0]
    if request.url.query:
        uri = f"{uri}?{request.url.query}"
    try:
        verify(
            secrets=secrets,
            method=request.method,
            uri=uri,
            body=body,
            signature_header=request.headers.get(SIGNATURE_HEADER),
            timestamp_header=request.headers.get(TIMESTAMP_HEADER),
            now_ms=int(time.time() * 1000),
            tolerance_seconds=settings.hubspot_webhook_tolerance_seconds,
        )
    except HubSpotSignatureError as exc:
        log.warning("hubspot webhook rejected: %s", exc)  # the reason stays in our logs
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature") from None

    try:
        events = parse_batch(body)
    except (ValidationError, ValueError):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "expected a JSON array of events"
        ) from None

    correlation_id = correlation_id_var.get() or ""
    headers = {k: v for k, v in request.headers.items() if k.lower() in STORED_HEADERS}
    stored = duplicates = 0
    for event, event_body in events:
        try:
            result = await insert_raw_event(
                session,
                source="hubspot",
                idempotency_key=event.key(),
                body=event_body,
                headers=headers,
                correlation_id=correlation_id,
            )
        except IdempotencyKeyReused:
            # Same event, different content: not something HubSpot should send. Keep the
            # first version, and don't fail the batch, or HubSpot retries it for a day.
            log.warning(
                "hubspot event key reused with a different body", extra={"key": event.key()}
            )
            duplicates += 1
            continue
        if result.duplicate:
            duplicates += 1
            continue
        await enqueue(
            session,
            kind=PROCESS_HUBSPOT_EVENT,
            payload={"raw_event_id": str(result.event_id)},
            correlation_id=correlation_id,
            max_attempts=settings.job_max_attempts,
            dedupe_key=f"{PROCESS_HUBSPOT_EVENT}:{result.event_id}",
        )
        stored += 1
    await session.commit()
    log.info("hubspot webhook accepted", extra={"stored": stored, "duplicates": duplicates})
    return HubSpotAccepted(stored=stored, duplicates=duplicates, correlation_id=correlation_id)
