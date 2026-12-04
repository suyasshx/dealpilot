import asyncio
import json
import time
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.api.app import create_app
from dealpilot.cli.simulate import build_scenarios, load_fixtures, signed_headers
from dealpilot.core.config import Settings
from dealpilot.db.models import Job, RawEvent
from tests.conftest import CALLS_SECRET, FIXTURES_DIR
from tests.integration.helpers import fixture_payload, post_payload

Sessions = async_sessionmaker[AsyncSession]


async def count(sessions: Sessions, model: Any) -> int:
    async with sessions() as s:
        return int(await s.scalar(select(func.count()).select_from(model)) or 0)


async def test_valid_call_is_stored_verbatim_and_enqueued(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("brandt_discovery_call")
    body = json.dumps(payload, indent=1).encode()  # odd formatting: must be stored byte-exact

    response = await post_payload(client, payload, key="k-1", body=body)

    assert response.status_code == 202
    data = response.json()
    assert data["duplicate"] is False
    assert response.headers["X-Correlation-Id"] == data["correlation_id"]
    async with sessionmaker() as s:
        raw = (await s.execute(select(RawEvent))).scalar_one()
        job = (await s.execute(select(Job))).scalar_one()
    assert raw.body == body
    assert raw.source == "call_recorder"
    assert "x-dealpilot-signature" in raw.headers
    assert job.kind == "process_raw_event"
    assert job.payload == {"raw_event_id": data["event_id"]}
    assert job.correlation_id == raw.correlation_id == data["correlation_id"]


async def test_email_endpoint_accepts_email(client: AsyncClient) -> None:
    response = await post_payload(client, fixture_payload("brandt_pricing_email"), key="e-1")
    assert response.status_code == 202


async def test_caller_correlation_id_is_reused(client: AsyncClient) -> None:
    payload = fixture_payload("lumen_soc2_discovery_call")
    body = json.dumps(payload).encode()
    headers = signed_headers(CALLS_SECRET, body, key="k-c") | {"X-Correlation-Id": "trace-abc-123"}
    response = await client.post("/webhooks/calls", content=body, headers=headers)
    assert response.json()["correlation_id"] == "trace-abc-123"


async def test_duplicate_delivery_returns_original_event_and_stores_once(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("brandt_discovery_call")
    first = await post_payload(client, payload, key="dup-key")
    second = await post_payload(client, payload, key="dup-key")

    assert second.status_code == 202
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert await count(sessionmaker, RawEvent) == 1
    assert await count(sessionmaker, Job) == 1


async def test_concurrent_duplicates_store_once(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("kessler_tisax_demo_call")
    responses = await asyncio.gather(
        *(post_payload(client, payload, key="race-key") for _ in range(8))
    )
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["event_id"] for r in responses}) == 1
    assert sum(not r.json()["duplicate"] for r in responses) == 1
    assert await count(sessionmaker, RawEvent) == 1
    assert await count(sessionmaker, Job) == 1


async def test_same_key_different_body_is_rejected(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("brandt_discovery_call")
    await post_payload(client, payload, key="k-409")
    response = await post_payload(client, {**payload, "title": "changed"}, key="k-409")
    assert response.status_code == 409
    assert await count(sessionmaker, RawEvent) == 1


@pytest.mark.parametrize(
    "variant", ["wrong_secret", "stale", "future", "missing_headers", "tampered"]
)
async def test_unauthentic_requests_are_rejected_and_not_stored(
    client: AsyncClient, sessionmaker: Sessions, variant: str
) -> None:
    body = json.dumps(fixture_payload("brandt_discovery_call")).encode()
    now = int(time.time())
    headers = {
        "wrong_secret": signed_headers("nope", body, key="k"),
        "stale": signed_headers(CALLS_SECRET, body, key="k", timestamp=now - 301),
        "future": signed_headers(CALLS_SECRET, body, key="k", timestamp=now + 301),
        "missing_headers": {"Idempotency-Key": "k"},
        "tampered": signed_headers(CALLS_SECRET, body, key="k"),
    }[variant]
    sent = body.replace(b"ISO 27001", b"ISO 27002") if variant == "tampered" else body

    response = await client.post("/webhooks/calls", content=sent, headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "invalid signature"}  # no hint why
    assert await count(sessionmaker, RawEvent) == 0


async def test_missing_idempotency_key(client: AsyncClient) -> None:
    body = json.dumps(fixture_payload("brandt_discovery_call")).encode()
    response = await client.post(
        "/webhooks/calls", content=body, headers=signed_headers(CALLS_SECRET, body, key=None)
    )
    assert response.status_code == 400


async def test_signed_but_invalid_payload_is_422_without_echoing_input(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("brandt_discovery_call")
    del payload["transcript"]
    response = await post_payload(client, payload, key="k-422")
    assert response.status_code == 422
    assert "Katrin" not in response.text
    assert await count(sessionmaker, RawEvent) == 0


async def test_call_payload_on_email_endpoint_is_rejected(client: AsyncClient) -> None:
    body = json.dumps(fixture_payload("brandt_discovery_call")).encode()
    # Signed with the calls secret but sent to /emails: wrong secret for that source.
    response = await client.post(
        "/webhooks/emails", content=body, headers=signed_headers(CALLS_SECRET, body, key="x")
    )
    assert response.status_code == 401


async def test_oversized_body_is_413(settings: Settings, engine: object) -> None:
    small = settings.model_copy(update={"webhook_max_body_bytes": 100})
    app = create_app(small)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="big")
    await app.state.engine.dispose()
    assert response.status_code == 413


async def test_unconfigured_secret_fails_closed(settings: Settings, engine: object) -> None:
    app = create_app(settings.model_copy(update={"calls_webhook_secrets": []}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="x")
    await app.state.engine.dispose()
    assert response.status_code == 503


async def test_rotated_secret_still_accepted(settings: Settings, engine: object) -> None:
    rotated = settings.model_copy(
        update={"calls_webhook_secrets": [SecretStr("brand-new"), SecretStr(CALLS_SECRET)]}
    )
    app = create_app(rotated)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="rot")
    await app.state.engine.dispose()
    assert response.status_code == 202


async def test_simulator_scenarios_behave_as_declared(
    client: AsyncClient, settings: Settings
) -> None:
    """Runs the CLI's own scenario list against the app: the simulator and API agree."""
    deliveries = build_scenarios(settings, load_fixtures(FIXTURES_DIR))
    assert len(deliveries) >= 12
    for d in deliveries:
        response = await client.post(d.path, content=d.body, headers=d.headers)
        assert response.status_code == d.expect_status, d.name
        if d.expect_duplicate is not None:
            assert response.json()["duplicate"] is d.expect_duplicate, d.name


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
