"""The JSON API: who gets in, what they see, and that a decision takes the same path as in Slack."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from dealpilot.changes.policy import POLICY_ID
from dealpilot.core.config import Settings
from dealpilot.db.models import (
    Approval,
    AuditLog,
    Deal,
    Document,
    Interaction,
    Job,
    JobRun,
    OutboxEvent,
    ProposedChange,
    User,
)
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.web.tokens import issue
from dealpilot.worker.kinds import PROPOSE_CHANGES
from dealpilot.worker.runner import Worker
from tests.conftest import make_settings
from tests.fakes import FakeCrm, FakeSlack
from tests.integration.helpers import (
    Sessions,
    drain,
    drain_relay,
    make_deal,
    outbox_events,
    slack_click,
    slack_post,
)

JONAS, LENA = "jonas.weber@complyco.example", "lena.hartmann@complyco.example"
Headers = dict[str, str]


@pytest.fixture
def settings(database_url: str, request: pytest.FixtureRequest) -> Settings:
    """As everywhere, except that a test can name Slack admins (parametrize, indirect)."""
    return make_settings(database_url, slack_admin_user_ids=getattr(request, "param", []))


async def token_for(sessions: Sessions, email: str) -> Headers:
    async with sessions() as s, s.begin():
        user = (await s.scalars(select(User).where(User.email == email))).one()
        token = await issue(s, user, "personal", timedelta(days=1))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def jonas(called: None, sessionmaker: Sessions) -> Headers:
    """Logged in as the owner of the Brandt deal."""
    return await token_for(sessionmaker, JONAS)


@pytest.fixture
async def lena(called: None, sessionmaker: Sessions) -> Headers:
    """Logged in as another rep."""
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Lena Hartmann", email=LENA, slack_user_id="ULENA"))
    return await token_for(sessionmaker, LENA)


async def change_id(sessions: Sessions, field: str) -> uuid.UUID:
    async with sessions() as s:
        found = await s.scalars(select(ProposedChange.id).where(ProposedChange.field == field))
        return found.one()


async def the_deal(sessions: Sessions) -> Deal:
    async with sessions() as s:
        return (await s.scalars(select(Deal))).one()


@pytest.fixture
async def decide(client: AsyncClient, sessionmaker: Sessions) -> Any:
    async def send(field: str, who: Headers, decision: str, **more: str) -> tuple[int, Any]:
        path = f"/api/changes/{await change_id(sessionmaker, field)}/decision"
        response = await client.post(path, json={"decision": decision, **more}, headers=who)
        return response.status_code, response.json()

    return send


async def test_nothing_without_a_valid_token(
    client: AsyncClient, sessionmaker: Sessions, jonas: Headers
) -> None:
    async with sessionmaker() as s, s.begin():
        user = (await s.scalars(select(User))).one()
        session = await issue(s, user, "session", timedelta(hours=1))
    deal = await the_deal(sessionmaker)
    change = await change_id(sessionmaker, "stage")
    for headers in (
        {},
        {"Authorization": "Bearer dp_guess"},
        {"Authorization": jonas["Authorization"].replace("Bearer", "Basic")},
        {"Authorization": f"Bearer {session}"},  # a browser session is not an API token
        {"Cookie": f"dealpilot_session={session}"},  # and a cookie is no use here at all
    ):
        for path in ("/api/deals", f"/api/deals/{deal.id}", "/api/status"):
            response = await client.get(path, headers=headers)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"
        response = await client.post(
            f"/api/changes/{change}/decision", json={"decision": "approve"}, headers=headers
        )
        assert response.status_code == 401
    assert (await the_deal(sessionmaker)).stage == "discovery"


async def test_deals_that_wait_for_a_decision_come_first(
    client: AsyncClient, sessionmaker: Sessions, jonas: Headers
) -> None:
    await make_deal(sessionmaker, "Aalto", hubspot_deal_id="77")
    response = await client.get("/api/deals", headers=jonas)
    assert response.headers["Cache-Control"] == "no-store"
    brandt, aalto = response.json()
    assert (brandt["account"], brandt["owner"], brandt["stage"]) == (
        "Brandt Spedition",
        "Jonas Weber",
        "discovery",
    )
    assert (brandt["waiting"], brandt["hubspot"]) == (7, "on_its_way")
    assert brandt["last_contact"].startswith("2026-12-01")
    assert (aalto["waiting"], aalto["hubspot"], aalto["owner"]) == (0, "up_to_date", None)
    second_page = await client.get("/api/deals?limit=1&offset=1", headers=jonas)
    assert [d["id"] for d in second_page.json()] == [aalto["id"]]
    assert (await client.get(f"/api/deals?offset={10**20}", headers=jonas)).status_code == 422


async def test_a_deal_shows_every_change_with_the_sentence_it_comes_from(
    client: AsyncClient, sessionmaker: Sessions, jonas: Headers, lena: Headers
) -> None:
    path = f"/api/deals/{(await the_deal(sessionmaker)).id}"
    detail = (await client.get(path, headers=jonas)).json()
    async with sessionmaker() as s:
        transcript = (await s.scalars(select(Interaction.content))).one()
    changes = {c["field"]: c for c in detail["changes"]}
    assert len(changes) == 10
    assert all(c["quote"] in transcript for c in changes.values())
    budget = changes["budget_max_eur"]
    assert (budget["label"], budget["old_value"], budget["new_value"]) == (
        "Budget (max)",
        None,
        30000,
    )
    assert (budget["status"], budget["decision"], budget["hubspot"]) == ("pending", None, None)
    unasked = changes["frameworks"]
    assert (unasked["status"], unasked["hubspot"]) == ("approved", "pending")
    assert (unasked["decision"]["by"], unasked["decision"]["value"]) == ("DealPilot", ["iso27001"])
    assert POLICY_ID not in str(detail)  # people see a name, not our internal id
    assert detail["fields"]["competitors"] == ["Certivo"]
    assert [(c["kind"], c["reading"]) for c in detail["conversations"]] == [("call", "done")]
    assert detail["deal"]["you_may_decide"] is True
    assert {h["action"] for h in detail["history"]} == {"deal.created", "deal.field_updated"}

    assert (await client.get(path, headers=lena)).json()["deal"]["you_may_decide"] is False
    assert (await client.get(f"/api/deals/{uuid.uuid4()}", headers=jonas)).status_code == 404


@pytest.mark.parametrize(
    ("status", "reading"),
    [("running", "in_progress"), ("dead", "failed"), ("succeeded", "failed")],
)
async def test_a_call_is_only_read_once_its_changes_are_proposed(
    client: AsyncClient, sessionmaker: Sessions, jonas: Headers, status: str, reading: str
) -> None:
    """By a second job. Here it has failed, and is tried again, has died, or was closed by an
    operator after that, as the runbook describes."""
    async with sessionmaker() as s, s.begin():
        job = (await s.scalars(select(Job).where(Job.kind == PROPOSE_CHANGES))).one()
        job.status = status
        await s.execute(update(JobRun).where(JobRun.job_id == job.id).values(outcome="failed"))
    path = f"/api/deals/{(await the_deal(sessionmaker)).id}"
    [call] = (await client.get(path, headers=jonas)).json()["conversations"]
    assert call["reading"] == reading


async def test_a_decision_takes_the_same_path_as_in_slack(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    jonas: Headers,
    decide: Any,
    fake_slack: FakeSlack,
    fake_crm: FakeCrm,
) -> None:
    assert await decide("budget_max_eur", jonas, "approve") == (200, {"outcome": "approved"})
    async with sessionmaker() as s:
        approval = (await s.scalars(select(Approval).where(Approval.actor_id != POLICY_ID))).one()
        written = (
            await s.scalars(
                select(AuditLog).where(
                    AuditLog.action == "deal.field_updated", AuditLog.field == "budget_max_eur"
                )
            )
        ).one()
    assert (approval.actor_type, approval.actor_id, approval.raw_event_id) == (
        "human_web",
        JONAS,
        None,
    )
    assert (written.actor_type, written.actor_id, written.new_value) == ("human_web", JONAS, 30000)

    await drain(worker)
    assert f"Applied by {JONAS}" in str(fake_slack.updates[-1]["blocks"])  # Slack knows
    await drain_relay(relay)
    deal = await the_deal(sessionmaker)
    assert fake_crm.deal_for(deal.id)[1]["dealpilot_budget_max_eur"] == "30000"  # so does HubSpot


async def test_edit_and_reject(sessionmaker: Sessions, jonas: Headers, decide: Any) -> None:
    status, answer = await decide("budget_max_eur", jonas, "edit", value="about thirty k")
    assert (status, answer["detail"]) == (422, "Use a whole number of euros, like 25000.")
    assert (await decide("budget_max_eur", jonas, "edit"))[0] == 422  # without a value
    assert (await decide("budget_max_eur", jonas, "approve", value="1"))[0] == 422  # with one
    assert (await decide("budget_max_eur", jonas, "delete"))[0] == 422
    assert (await the_deal(sessionmaker)).budget_max_eur is None

    edited = await decide("budget_max_eur", jonas, "edit", value="28,000")
    assert edited == (200, {"outcome": "edited"})
    assert await decide("stage", jonas, "reject") == (200, {"outcome": "rejected"})
    deal = await the_deal(sessionmaker)
    assert (deal.budget_max_eur, deal.stage) == (28000, "discovery")


async def test_only_the_owner_or_an_admin_decides(
    sessionmaker: Sessions, lena: Headers, decide: Any
) -> None:
    status, answer = await decide("stage", lena, "approve")
    assert status == 403
    assert "deal owner" in answer["detail"]
    assert (await the_deal(sessionmaker)).stage == "discovery"
    async with sessionmaker() as s:
        refused = AuditLog.action == "change.decision_refused"
        trail = (await s.scalars(select(AuditLog).where(refused))).one()
    assert (trail.actor_type, trail.actor_id) == ("human_web", LENA)


@pytest.mark.parametrize("settings", [["ULENA"]], indirect=True)
async def test_an_admin_in_slack_is_an_admin_here(
    sessionmaker: Sessions, lena: Headers, decide: Any
) -> None:
    assert await decide("stage", lena, "approve") == (200, {"outcome": "approved"})
    assert (await the_deal(sessionmaker)).stage == "demo"


async def test_a_decision_is_made_once(
    client: AsyncClient, sessionmaker: Sessions, jonas: Headers, decide: Any
) -> None:
    change = await change_id(sessionmaker, "economic_buyer")
    await slack_post(client, slack_click("approve", str(change), "UJONAS"))
    status, answer = await decide("economic_buyer", jonas, "reject")
    assert (status, answer["detail"]) == (409, "this was already decided")
    events = [e for e in await outbox_events(sessionmaker) if e.proposed_change_id == change]
    assert len(events) == 1

    async with sessionmaker() as s, s.begin():  # somebody else was faster, in another way
        await s.execute(update(Deal).values(stage="evaluation", row_version=Deal.row_version + 1))
    status, answer = await decide("stage", jonas, "approve")
    assert status == 409
    assert "has changed" in answer["detail"]
    assert (await the_deal(sessionmaker)).stage == "evaluation"
    async with sessionmaker() as s:  # and it is marked, although the answer was an error
        conflict = select(ProposedChange.status).where(ProposedChange.field == "stage")
        assert await s.scalar(conflict) == "conflict"

    unknown = await client.post(
        f"/api/changes/{uuid.uuid4()}/decision", json={"decision": "approve"}, headers=jonas
    )
    assert unknown.status_code == 404


async def test_deciding_the_last_change_drafts_the_follow_up(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, jonas: Headers, decide: Any
) -> None:
    path = f"/api/deals/{(await the_deal(sessionmaker)).id}"
    for change in (await client.get(path, headers=jonas)).json()["changes"]:
        if change["status"] == "pending":
            assert (await decide(change["field"], jonas, "approve"))[0] == 200
    await drain(worker)
    async with sessionmaker() as s:
        assert (await s.scalars(select(Document.kind))).all() == ["follow_up_email"]
    detail = (await client.get(path, headers=jonas)).json()
    assert detail["deal"]["waiting"] == 1  # the email
    [email] = detail["documents"]
    assert (email["kind"], email["status"]) == ("follow_up_email", "draft")


async def test_the_status(client: AsyncClient, sessionmaker: Sessions, jonas: Headers) -> None:
    async with sessionmaker() as s, s.begin():
        first = select(OutboxEvent.id).order_by(OutboxEvent.seq).limit(1).scalar_subquery()
        await s.execute(update(OutboxEvent).where(OutboxEvent.id == first).values(status="dead"))
    answer = (await client.get("/api/status?days=30", headers=jonas)).json()
    assert answer["alarms"][0].startswith("1 change(s) for HubSpot are dead and hold back 2 more")
    assert (answer["status"]["days"], answer["status"]["proposals"]["open"]) == (30, 7)
    assert answer["status"]["models"][0]["purpose"] == "extract"
    deals = (await client.get("/api/deals", headers=jonas)).json()
    assert deals[0]["hubspot"] == "stuck"


async def test_a_body_can_only_be_so_long(client: AsyncClient) -> None:
    async def endless() -> AsyncIterator[bytes]:
        for _ in range(300):
            yield b" " * 1_000

    path = f"/api/changes/{uuid.uuid4()}/decision"
    json_type = {"Content-Type": "application/json"}
    assert (await client.post(path, content=endless(), headers=json_type)).status_code == 413
