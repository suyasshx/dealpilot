"""M3 end to end: extraction -> proposals -> auto-apply / Slack review -> deal + outbox."""

from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.changes.policy import POLICY_ID
from dealpilot.db import audit
from dealpilot.db.models import (
    Approval,
    AuditLog,
    Deal,
    Extraction,
    Interaction,
    OutboxEvent,
    ProposedChange,
    RawEvent,
    ReviewMessage,
    User,
)
from dealpilot.worker import queue
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.runner import Worker
from tests.fakes import FakeSlack
from tests.integration.helpers import (
    fixture_payload,
    post_payload,
    slack_click,
    slack_edit,
    slack_post,
)

Sessions = async_sessionmaker[AsyncSession]
OWNER = "UJONAS"
AUTO = {"frameworks", "competitors", "next_step"}
PENDING = {
    "stage",
    "budget_min_eur",
    "budget_max_eur",
    "economic_buyer",
    "compelling_event",
    "compelling_event_date",
    "next_step_date",
}


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


async def all_of(sessions: Sessions, model: Any) -> list[Any]:
    async with sessions() as s:
        return list((await s.execute(select(model))).scalars())


async def deal_now(sessions: Sessions) -> Deal:
    async with sessions() as s:
        return (await s.execute(select(Deal))).scalar_one()


async def change_for(sessions: Sessions, field: str, status: str = "pending") -> ProposedChange:
    async with sessions() as s:
        return (
            await s.execute(
                select(ProposedChange).where(
                    ProposedChange.field == field, ProposedChange.status == status
                )
            )
        ).scalar_one()


async def count(sessions: Sessions, model: Any) -> int:
    async with sessions() as s:
        return int(await s.scalar(select(func.count()).select_from(model)) or 0)


@pytest.fixture
async def reviewed(client: AsyncClient, worker: Worker, sessionmaker: Sessions) -> None:
    """A rep linked to Slack, then the Brandt call: ingest -> extract -> propose -> notify."""
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Jonas Weber", email="jonas.weber@complyco.example", slack_user_id=OWNER))
    response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    assert response.status_code == 202
    await drain(worker)


@pytest.mark.usefixtures("reviewed")
async def test_low_risk_changes_apply_and_the_rest_go_to_slack(
    sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    changes = await all_of(sessionmaker, ProposedChange)
    assert {c.field for c in changes if c.status == "approved"} == AUTO
    assert {c.field for c in changes if c.status == "pending"} == PENDING
    assert all(c.evidence_quote for c in changes)

    deal = await deal_now(sessionmaker)
    assert deal.frameworks == ["iso27001"]
    assert deal.competitors == ["Certivo"]
    assert deal.next_step == "Send ISO 27001 proposal"
    assert deal.next_step_date is None  # a date always waits for a human
    assert deal.stage == "discovery"  # stage always waits for a human
    assert deal.budget_max_eur is None

    approvals = await all_of(sessionmaker, Approval)
    assert {(a.actor_type, a.actor_id) for a in approvals} == {("policy", POLICY_ID)}
    outbox = await all_of(sessionmaker, OutboxEvent)
    assert sorted(o.payload["field"] for o in outbox) == sorted(AUTO)
    assert {o.event_type for o in outbox} == {"set_deal_property"}

    # One review message, sent to the deal owner, with buttons only for pending changes.
    [post] = fake_slack.posts
    assert post["channel"] == OWNER
    actions = [b for b in post["blocks"] if b["type"] == "actions"]
    assert len(actions) == len(PENDING) + 1  # + "Approve all"
    [message] = await all_of(sessionmaker, ReviewMessage)
    assert message.channel == f"D-{OWNER}"


@pytest.mark.usefixtures("reviewed")
async def test_owner_approves_in_slack(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    change = await change_for(sessionmaker, "budget_max_eur")
    response = await slack_post(client, slack_click("approve", str(change.id), OWNER))
    assert response.status_code == 200

    deal = await deal_now(sessionmaker)
    assert deal.budget_max_eur == 30000
    approved = await change_for(sessionmaker, "budget_max_eur", status="approved")
    async with sessionmaker() as s:
        approval = (
            await s.execute(select(Approval).where(Approval.proposed_change_id == approved.id))
        ).scalar_one()
        raw = await s.get(RawEvent, approval.raw_event_id)
    assert (approval.actor_type, approval.actor_id, approval.decision) == (
        "human_slack",
        OWNER,
        "approve",
    )
    assert raw is not None
    assert b"legacy-verification-token" not in raw.body  # credential not stored
    assert await count(sessionmaker, OutboxEvent) == len(AUTO) + 1

    await drain(worker)  # the queued refresh re-renders the Slack message
    assert len(fake_slack.updates) == 1


@pytest.mark.usefixtures("reviewed")
async def test_someone_else_cannot_decide(
    client: AsyncClient, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    change = await change_for(sessionmaker, "stage")
    await slack_post(client, slack_click("approve", str(change.id), "USTRANGER"))
    assert (await change_for(sessionmaker, "stage")).id == change.id  # still pending
    assert (await deal_now(sessionmaker)).stage == "discovery"
    assert fake_slack.responses == [
        "Only the deal owner (or a DealPilot admin) can decide these CRM updates."
    ]
    actions = {a.action for a in await all_of(sessionmaker, AuditLog)}
    assert "change.decision_refused" in actions


@pytest.mark.usefixtures("reviewed")
async def test_admins_can_decide_any_deal(
    client: AsyncClient, sessionmaker: Sessions, settings: Any
) -> None:
    from httpx import ASGITransport

    from dealpilot.api.app import create_app

    app = create_app(
        settings.model_copy(update={"slack_admin_user_ids": ["UADMIN"]}), slack=FakeSlack()
    )
    change = await change_for(sessionmaker, "stage")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as admin:
        await slack_post(admin, slack_click("approve", str(change.id), "UADMIN"))
    await app.state.engine.dispose()
    assert (await deal_now(sessionmaker)).stage == "demo"


@pytest.mark.usefixtures("reviewed")
async def test_bad_signature_is_rejected_and_nothing_happens(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = await change_for(sessionmaker, "stage")
    raw_before = await count(sessionmaker, RawEvent)
    response = await slack_post(
        client, slack_click("approve", str(change.id), OWNER), secret="wrong"
    )
    assert response.status_code == 401
    assert await count(sessionmaker, RawEvent) == raw_before
    assert (await deal_now(sessionmaker)).stage == "discovery"


@pytest.mark.usefixtures("reviewed")
async def test_double_clicks_decide_once(client: AsyncClient, sessionmaker: Sessions) -> None:
    change = await change_for(sessionmaker, "economic_buyer")
    click = slack_click("approve", str(change.id), OWNER, trigger="same-trigger")
    assert (await slack_post(client, click)).status_code == 200
    assert (await slack_post(client, click)).status_code == 200  # Slack retry: same trigger
    again = slack_click("approve", str(change.id), OWNER, trigger="second-click")
    assert (await slack_post(client, again)).status_code == 200  # a real second click

    async with sessionmaker() as s:
        approvals = await s.scalar(
            select(func.count())
            .select_from(Approval)
            .where(Approval.proposed_change_id == change.id)
        )
        events = await s.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.proposed_change_id == change.id)
        )
    assert approvals == 1
    assert events == 1


@pytest.mark.usefixtures("reviewed")
async def test_edit_opens_a_modal_and_validates_input(
    client: AsyncClient, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    change = await change_for(sessionmaker, "budget_max_eur")
    await slack_post(client, slack_click("edit", str(change.id), OWNER))
    [view] = fake_slack.views
    assert view["private_metadata"] == str(change.id)

    bad = await slack_post(client, slack_edit(str(change.id), "about thirty k", OWNER, "t1"))
    assert bad.json()["response_action"] == "errors"
    assert (await change_for(sessionmaker, "budget_max_eur")).id == change.id  # still pending

    good = await slack_post(client, slack_edit(str(change.id), "28,000", OWNER, "t2"))
    assert good.json() == {"response_action": "clear"}
    assert (await deal_now(sessionmaker)).budget_max_eur == 28000
    async with sessionmaker() as s:
        approval = (
            await s.execute(select(Approval).where(Approval.proposed_change_id == change.id))
        ).scalar_one()
    assert (approval.decision, approval.final_value) == ("edit", 28000)


@pytest.mark.usefixtures("reviewed")
async def test_reject_changes_nothing_in_the_deal(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = await change_for(sessionmaker, "stage")
    await slack_post(client, slack_click("reject", str(change.id), OWNER))
    assert (await change_for(sessionmaker, "stage", status="rejected")).id == change.id
    assert (await deal_now(sessionmaker)).stage == "discovery"
    assert await count(sessionmaker, OutboxEvent) == len(AUTO)


@pytest.mark.usefixtures("reviewed")
async def test_approve_all(client: AsyncClient, sessionmaker: Sessions) -> None:
    [extraction] = await all_of(sessionmaker, Extraction)
    await slack_post(client, slack_click("approve_all", str(extraction.id), OWNER))
    statuses = {c.status for c in await all_of(sessionmaker, ProposedChange)}
    assert statuses == {"approved"}
    deal = await deal_now(sessionmaker)
    assert (deal.stage, deal.budget_min_eur, deal.compelling_event_date) == (
        "demo",
        25000,
        date(2027, 6, 30),
    )
    assert await count(sessionmaker, OutboxEvent) == len(AUTO) + len(PENDING)


@pytest.mark.usefixtures("reviewed")
async def test_approving_after_the_deal_changed_is_a_conflict_not_an_overwrite(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = await change_for(sessionmaker, "compelling_event")
    async with sessionmaker() as s, s.begin():  # someone edits the deal in the meantime
        deal = (await s.execute(select(Deal))).scalar_one()
        deal.compelling_event = "Board decided: certify by June"

    await slack_post(client, slack_click("approve", str(change.id), OWNER))
    assert (await change_for(sessionmaker, "compelling_event", status="conflict")).id == change.id
    assert (await deal_now(sessionmaker)).compelling_event == "Board decided: certify by June"
    async with sessionmaker() as s:
        events = await s.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.proposed_change_id == change.id)
        )
    assert events == 0


async def test_a_human_crm_edit_after_the_call_blocks_the_proposal(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    response = await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    assert response.status_code == 202
    await worker.run_once()  # process the event (creates the deal)
    await worker.run_once()  # extract
    async with sessionmaker() as s, s.begin():  # a rep edits next_step in HubSpot (M4 webhook)
        deal = (await s.execute(select(Deal))).scalar_one()
        audit.record(
            s,
            actor_type="human_crm",
            actor_id="hubspot-user-7",
            action="crm.edit",
            entity_type="deal",
            entity_id=deal.id,
            field="next_step",
            new="Waiting for legal",
        )
    await drain(worker)

    change = await change_for(sessionmaker, "next_step", status="conflict")
    assert change.new_value == "Send ISO 27001 proposal"
    assert (await deal_now(sessionmaker)).next_step is None  # not auto-applied over a human


@pytest.mark.usefixtures("reviewed")
async def test_a_newer_conversation_supersedes_undecided_proposals(
    worker: Worker, sessionmaker: Sessions, settings: Any
) -> None:
    [interaction] = await all_of(sessionmaker, Interaction)
    async with sessionmaker() as s, s.begin():
        await queue.enqueue(
            s,
            kind=EXTRACT_INTERACTION,
            correlation_id="re-run",
            payload={"interaction_id": str(interaction.id)},
            max_attempts=settings.job_max_attempts,
        )
    await drain(worker)

    changes = await all_of(sessionmaker, ProposedChange)
    superseded = {c.field for c in changes if c.status == "superseded"}
    pending = [c for c in changes if c.status == "pending"]
    assert superseded == PENDING
    assert {c.field for c in pending} == PENDING  # re-proposed from the newer extraction
    assert len({c.extraction_id for c in pending}) == 1


async def test_without_slack_the_review_is_logged_not_lost(
    client: AsyncClient, sessionmaker: Sessions, settings: Any, fake_llm: Any
) -> None:
    from dealpilot.worker.handlers import build_handlers

    worker = Worker(sessionmaker, settings, build_handlers(fake_llm, slack=None))
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)
    assert await count(sessionmaker, ReviewMessage) == 0
    assert len(
        [c for c in await all_of(sessionmaker, ProposedChange) if c.status == "pending"]
    ) == len(PENDING)


@pytest.mark.usefixtures("reviewed")
async def test_someone_else_cannot_submit_an_edit(
    client: AsyncClient, sessionmaker: Sessions
) -> None:
    change = await change_for(sessionmaker, "budget_max_eur")
    response = await slack_post(client, slack_edit(str(change.id), "99999", "USTRANGER"))
    assert response.json()["response_action"] == "errors"
    assert (await change_for(sessionmaker, "budget_max_eur")).id == change.id  # still pending
    assert (await deal_now(sessionmaker)).budget_max_eur is None
