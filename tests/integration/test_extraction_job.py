import json
import uuid
from decimal import Decimal
from typing import Any

import anthropic
import httpx2
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.core.config import Settings
from dealpilot.db.models import AuditLog, Extraction, Interaction, Job, LlmCall
from dealpilot.worker import queue
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.runner import Worker
from tests.fakes import FakeLlm, brandt_insights
from tests.integration.helpers import fixture_payload, post_payload

Sessions = async_sessionmaker[AsyncSession]


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


async def all_of(sessions: Sessions, model: Any) -> list[Any]:
    async with sessions() as s:
        return list((await s.execute(select(model))).scalars())


async def ingest_brandt(client: AsyncClient, worker: Worker) -> None:
    response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    assert response.status_code == 202
    await drain(worker)


async def test_extraction_is_stored_with_calls_cost_and_versions(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    await ingest_brandt(client, worker)

    [extraction] = await all_of(sessionmaker, Extraction)
    [call] = await all_of(sessionmaker, LlmCall)
    [interaction] = await all_of(sessionmaker, Interaction)
    assert extraction.interaction_id == interaction.id
    assert extraction.version == 1
    assert extraction.status == "succeeded"
    assert extraction.model == "claude-haiku-5-5"
    assert extraction.prompt_version == "extract.v1"
    assert extraction.schema_version == "deal_insights.v1"
    assert extraction.insights is not None
    assert extraction.insights["frameworks"][0]["value"] == "iso27001"
    assert extraction.dropped_fields == []
    assert call.extraction_id == extraction.id
    assert call.cost_usd == extraction.cost_usd > Decimal(0)
    # The model saw the stored transcript, not a re-parsed copy of the webhook.
    assert interaction.content in fake_llm.requests[0].user


async def test_requeue_creates_next_version_and_keeps_the_old_one(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, settings: Settings
) -> None:
    await ingest_brandt(client, worker)
    [interaction] = await all_of(sessionmaker, Interaction)
    async with sessionmaker() as s, s.begin():
        await queue.enqueue(
            s, kind=EXTRACT_INTERACTION, payload={"interaction_id": str(interaction.id)},
            correlation_id="manual", max_attempts=settings.job_max_attempts,
        )  # fmt: skip
    await drain(worker)

    versions = sorted(e.version for e in await all_of(sessionmaker, Extraction))
    assert versions == [1, 2]


async def test_unsupported_quotes_are_dropped_and_recorded(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    data = brandt_insights()
    data["budget"]["quote"] = "our budget is one million euros"
    fake_llm.script(json.dumps(data))
    await ingest_brandt(client, worker)

    [extraction] = await all_of(sessionmaker, Extraction)
    assert extraction.insights is not None
    assert extraction.insights["budget"] is None
    assert extraction.dropped_fields == [
        {"path": "budget", "quote": "our budget is one million euros", "reason": "not_found"}
    ]


async def test_invalid_output_is_stored_as_invalid_with_every_paid_call(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    fake_llm.script("{broken")
    await ingest_brandt(client, worker)

    [extraction] = await all_of(sessionmaker, Extraction)
    calls = await all_of(sessionmaker, LlmCall)
    assert extraction.status == "invalid"
    assert extraction.insights is None
    assert len(calls) == 3  # extraction_max_attempts default
    assert extraction.cost_usd == sum(c.cost_usd for c in calls)
    actions = {a.action for a in await all_of(sessionmaker, AuditLog)}
    assert "extraction.invalid" in actions
    # The job itself succeeded: the outcome is recorded; retrying the job won't change it.
    assert {j.status for j in await all_of(sessionmaker, Job)} == {"succeeded"}


def _api_error(status: int) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, request=request, json={"error": {"message": "x"}})
    cls = {401: anthropic.AuthenticationError, 529: anthropic.InternalServerError}[status]
    return cls("api error", response=response, body=None)


async def test_auth_error_kills_the_job_at_once(
    client: AsyncClient, sessionmaker: Sessions, settings: Settings
) -> None:
    worker = Worker(sessionmaker, settings, build_handlers(FakeLlm(_api_error(401))))
    await ingest_brandt(client, worker)
    jobs = {j.kind: j for j in await all_of(sessionmaker, Job)}
    assert jobs["extract_interaction"].status == "dead"
    assert jobs["extract_interaction"].attempts == 1
    assert await all_of(sessionmaker, Extraction) == []


async def test_overloaded_api_is_retried_later(
    client: AsyncClient, sessionmaker: Sessions, settings: Settings
) -> None:
    worker = Worker(sessionmaker, settings, build_handlers(FakeLlm(_api_error(529))))
    await ingest_brandt(client, worker)
    jobs = {j.kind: j for j in await all_of(sessionmaker, Job)}
    assert jobs["extract_interaction"].status == "queued"  # waiting for its backoff
    assert "InternalServerError" in (jobs["extract_interaction"].last_error or "")


async def test_unmatched_interaction_is_not_extracted(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    payload = fixture_payload("lumen_soc2_discovery_call")
    payload["participants"] = [{"name": "Jonas Weber", "email": "jonas.weber@complyco.example"}]
    await post_payload(client, payload, key="internal")
    await drain(worker)
    assert {j.kind for j in await all_of(sessionmaker, Job)} == {"process_raw_event"}
    assert fake_llm.requests == []


async def test_missing_interaction_is_permanent(
    sessionmaker: Sessions, worker: Worker, settings: Settings
) -> None:
    async with sessionmaker() as s, s.begin():
        await queue.enqueue(
            s, kind=EXTRACT_INTERACTION, payload={"interaction_id": str(uuid.uuid4())},
            correlation_id="c", max_attempts=settings.job_max_attempts,
        )  # fmt: skip
    await drain(worker)
    [job] = await all_of(sessionmaker, Job)
    assert job.status == "dead"
