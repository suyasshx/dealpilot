"""Fill a migrated, empty database with the sample data: python -m dealpilot.demo.build

Nothing is made up here. The calls come in as signed webhooks, and the worker and the relay do
their work, so the result is what DealPilot makes of these calls. It is also a test of all of it:
if anything is left over, the build fails.
"""

import asyncio
import json
import os
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.api.app import create_app
from dealpilot.cli.crm import seed_crm
from dealpilot.cli.simulate import signed_headers
from dealpilot.core.config import Settings
from dealpilot.db.models import Deal, Document, ProposedChange, User
from dealpilot.demo.stand_ins import RememberedCrm, SavedAnswers
from dealpilot.evals.answers import SavedAnswer, load_answers
from dealpilot.ingestion.schemas import CallCompleted, call_to_draft
from dealpilot.ops.status import alarms, load_status
from dealpilot.outbox.admin import queue_backfill
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.review.service import from_web, new_proposal, review_changes, review_document
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.runner import Worker

DATA = Path(__file__).resolve().parents[3] / "data"
ANSWERS = DATA / "evals" / "qwen3-4b_extract.v2.jsonl"
GUEST = "jonas.weber@complyco.example"  # the rep a guest plays


def demo_settings(database_url: str) -> Settings:
    """The defaults, and nothing from the environment: no key can get in here by mistake. With
    a secret that nobody knows, nobody can send calls either."""
    return Settings.model_construct(
        database_url=database_url,
        calls_webhook_secrets=[SecretStr(secrets.token_hex(32))],
        llm_provider="ollama",  # the saved answers came from there
    )


def sample_calls() -> list[tuple[dict[str, Any], SavedAnswer]]:
    """Every sample call that has a saved answer, the oldest first."""
    calls = []
    for answer in load_answers(ANSWERS):
        if answer.round == 1:
            places = (DATA / "synthetic" / folder for folder in ("transcripts", "fixtures"))
            [file] = [f for place in places if (f := place / f"{answer.call}.json").exists()]
            calls.append((json.loads(file.read_text(encoding="utf-8")), answer))
    return sorted(calls, key=lambda call: str(call[0]["started_at"]))


def said_in(payload: dict[str, Any]) -> str:
    return call_to_draft(CallCompleted.model_validate(payload)).content


async def build(settings: Settings) -> None:
    calls = sample_calls()
    app = create_app(settings)
    sessions: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    model = SavedAnswers({said_in(payload): answer for payload, answer in calls})
    crm = RememberedCrm()
    worker = Worker(sessions, settings, build_handlers(model, crm=crm))
    relay = OutboxRelay(sessions, settings, crm)

    async def work() -> None:
        while await worker.run_once() or await relay.run_once():
            pass

    async with sessions() as s, s.begin():
        await seed_crm(s, json.loads((DATA / "synthetic/crm_seed.json").read_text("utf-8")))
        await queue_backfill(s, correlation_id="demo")
    await work()

    [secret] = settings.calls_webhook_secrets
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as client:
        for payload, answer in calls:
            body = json.dumps(payload).encode()
            headers = signed_headers(secret.get_secret_value(), body, key=answer.call)
            (await client.post("/webhooks/calls", content=body, headers=headers)).raise_for_status()
            await work()

    await _finish_one(sessions, settings, work)
    await work()
    async with sessions() as s:
        left = alarms(await load_status(s, days=1))
    await app.state.engine.dispose()
    if left:
        raise SystemExit(f"the sample data has problems: {left}")


async def _finish_one(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    work: Callable[[], Awaitable[None]],
) -> None:
    """One deal that shows where it leads: every change decided, the email and a proposal
    approved."""
    async with sessions() as s:
        by = from_web((await s.scalars(select(User).where(User.email == GUEST))).one(), settings)
        deal = (await s.scalars(select(Deal).where(Deal.name.like("Brandt%")))).one()
        open_changes = select(ProposedChange).where(
            ProposedChange.deal_id == deal.id, ProposedChange.status == "pending"
        )
        changes = list(await s.scalars(open_changes))
        await review_changes(s, settings, changes, by=by, decision="approve")
        await s.commit()
        await work()  # drafts the email
        email = (await s.scalars(select(Document).where(Document.deal_id == deal.id))).one()
        await review_document(s, settings, email, by=by, decision="approve")
        offer = await new_proposal(
            s, settings, deal, by=by, years=2, include_audit=True, discount_percent=5
        )
        assert offer is not None
        await review_document(s, settings, offer, by=by, decision="approve")
        await s.commit()


if __name__ == "__main__":
    asyncio.run(build(demo_settings(os.environ["DATABASE_URL"])))
    print("the demo's sample data is ready")
