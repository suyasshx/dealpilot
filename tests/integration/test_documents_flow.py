"""M5 end to end: decided changes -> follow-up email; priced deal -> proposal -> HubSpot amount."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import undefer

from dealpilot.api.app import create_app
from dealpilot.changes.settled import draft_follow_up_if_settled
from dealpilot.core.config import Settings
from dealpilot.db import audit
from dealpilot.db.models import (
    Account,
    AuditLog,
    Deal,
    Document,
    Extraction,
    Interaction,
    LlmCall,
    OutboxEvent,
    ProposedChange,
    User,
)
from dealpilot.documents.content import EmailContent, ProposalContent
from dealpilot.documents.follow_up import Draft
from dealpilot.documents.service import DraftError, draft_proposal
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.slack.documents import APPROVE, BODY, EDIT, EDIT_CALLBACK, REJECT, SUBJECT
from dealpilot.worker import queue as jobs
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.runner import Worker
from tests.fakes import BRANDT_INSIGHTS, FakeCrm, FakeLlm, FakeSlack
from tests.integration.helpers import (
    Sessions,
    drain_relay,
    fixture_payload,
    hubspot_change,
    hubspot_post,
    make_jobs_due,
    post_payload,
    slack_click,
    slack_post,
)

OWNER, ADMIN = "UJONAS", "UADMIN"
TODAY = datetime.now(UTC).date()
GOOD = Draft(
    subject="Your path to ISO 27001",
    body="Thank you for the call on 1 December 2026. You need ISO 27001 by 30 June 2027, because "
    "a retail customer's supplier audit requires it.\n\nOur next step is to send you the ISO "
    "27001 proposal on 4 December 2026. Please reply if you have any questions until then.",
)


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


async def documents(sessions: Sessions) -> list[Document]:
    async with sessions() as s:
        rows = select(Document).order_by(Document.created_at).options(undefer(Document.pdf))
        return list((await s.execute(rows)).scalars())


async def one(sessions: Sessions, model: Any, *where: Any) -> Any:
    async with sessions() as s:
        return (await s.execute(select(model).where(*where))).scalar_one()


async def draft(sessions: Sessions, settings: Settings, **options: Any) -> Document:
    deal = await one(sessions, Deal)
    async with sessions() as s, s.begin():
        values = {"actor_type": "human_slack", "actor_id": OWNER, "today": TODAY, **options}
        return await draft_proposal(s, deal.id, settings=settings, **values)


@pytest.fixture
async def called(client: AsyncClient, worker: Worker, sessionmaker: Sessions) -> None:
    """The Brandt call, processed: 4 changes applied by policy, 6 waiting for Jonas."""
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Jonas Weber", email="jonas.weber@complyco.example", slack_user_id=OWNER))
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)


@pytest.fixture
async def sized(called: None, sessionmaker: Sessions) -> None:
    """The deal can be priced: its company size is known."""
    async with sessionmaker() as s, s.begin():
        await s.execute(update(Account).values(employee_count=140))


@pytest.fixture
async def admin(settings: Settings, fake_slack: FakeSlack) -> AsyncIterator[AsyncClient]:
    """The same API, where UADMIN is an admin."""
    app = create_app(
        settings.model_copy(update={"slack_admin_user_ids": [ADMIN]}), slack=fake_slack
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


async def settle(client: AsyncClient, sessions: Sessions, worker: Worker) -> None:
    extraction = await one(sessions, Extraction)
    await slack_post(client, slack_click("approve_all", str(extraction.id), OWNER))
    await drain(worker)


# --- follow-up email --------------------------------------------------------------------


@pytest.mark.usefixtures("called")
async def test_the_follow_up_is_drafted_once_every_change_is_decided(
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
    fake_slack: FakeSlack,
) -> None:
    assert await documents(sessionmaker) == []  # seven changes are still open
    fake_llm.script(GOOD.model_dump_json())
    await settle(client, sessionmaker, worker)

    [email] = await documents(sessionmaker)
    assert (email.kind, email.version, email.status) == ("follow_up_email", 1, "draft")
    content = EmailContent.model_validate(email.content)
    assert [p.name for p in content.to] == ["Katrin Vogel", "Markus Lenz"]  # not our own people
    assert content.body.startswith("Hi Katrin and Markus,\n\nThank you for the call")
    assert content.facts == {
        "Call": "1 December 2026",
        "What they need": "ISO 27001",
        "Why now": "Retail customer's supplier audit requires ISO 27001",
        "Needed by": "30 June 2027",
        "Agreed next step": "Send ISO 27001 proposal",
        "When": "4 December 2026",
    }

    asked = fake_llm.requests[-1].user
    call = await one(sessionmaker, Interaction)
    assert call.content[:200] not in asked  # never the transcript...
    assert "30000" not in asked  # ...nor our own notes
    cost = await one(sessionmaker, LlmCall, LlmCall.document_id == email.id)
    assert (cost.purpose, cost.extraction_id) == ("follow_up", None)
    assert fake_slack.posts[-1]["text"].startswith("Follow-up email for Brandt")


@pytest.mark.usefixtures("called")
async def test_only_the_customers_people_on_the_call_are_addressed(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    async with sessionmaker() as s, s.begin():
        call = (await s.execute(select(Interaction))).scalar_one()
        consultant = {"name": "Eva Extern", "email": "eva@consulting.example", "internal": False}
        call.participants = [*call.participants, consultant]
    await settle(client, sessionmaker, worker)
    [email] = await documents(sessionmaker)
    to = EmailContent.model_validate(email.content).to
    assert [p.name for p in to] == ["Katrin Vogel", "Markus Lenz"]


@pytest.mark.usefixtures("called")
async def test_a_call_gets_one_follow_up_even_if_it_is_extracted_again(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, settings: Settings
) -> None:
    await settle(client, sessionmaker, worker)
    first = await one(sessionmaker, Extraction)
    async with sessionmaker() as s, s.begin():
        again = Extraction(
            interaction_id=first.interaction_id,
            version=2,
            status="succeeded",
            model="m",
            prompt_version="p",
            schema_version="s",
        )
        s.add(again)
        await s.flush()
        await draft_follow_up_if_settled(
            s, again.id, correlation_id="again", max_attempts=settings.job_max_attempts
        )
    await drain(worker)
    assert len(await documents(sessionmaker)) == 1


@pytest.fixture
def nothing_new() -> str:
    """What the model says about a call without a single new fact."""
    empty: dict[str, Any] = {
        key: [] if isinstance(value, list) else None for key, value in BRANDT_INSIGHTS.items()
    }
    empty["meddpicc"] = dict.fromkeys(BRANDT_INSIGHTS["meddpicc"])
    return json.dumps(empty)


@pytest.mark.usefixtures("called")
async def test_a_call_that_changes_nothing_still_gets_a_follow_up(
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
    nothing_new: str,
) -> None:
    fake_llm.script(nothing_new)
    second_call = {**fixture_payload("brandt_discovery_call"), "call_id": "rec_second"}
    await post_payload(client, second_call, key="k2")
    await drain(worker)
    [email] = await documents(sessionmaker)  # for the second call; the first is still open
    latest = await one(sessionmaker, Interaction, Interaction.source_ref == "rec_second")
    extraction = await one(sessionmaker, Extraction, Extraction.id == email.extraction_id)
    assert extraction.interaction_id == latest.id


@pytest.mark.usefixtures("called")
async def test_only_the_latest_call_gets_a_follow_up(
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
    nothing_new: str,
) -> None:
    first = await one(sessionmaker, Extraction)
    fake_llm.script(nothing_new)
    later = {"call_id": "rec_second", "started_at": "2026-12-08T09:00:00+01:00"}
    second_call = {**fixture_payload("brandt_discovery_call"), **later}
    await post_payload(client, second_call, key="k2")
    await drain(worker)
    [email] = await documents(sessionmaker)
    assert email.extraction_id != first.id

    # Deciding the first call's changes now is fine, but nobody wants an email about it.
    await slack_post(client, slack_click("approve_all", str(first.id), OWNER))
    await drain(worker)
    assert len(await documents(sessionmaker)) == 1


@pytest.mark.usefixtures("called")
async def test_two_jobs_for_one_call_leave_one_email(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_llm: FakeLlm
) -> None:
    complete = fake_llm.complete

    async def slow_model(request: Any) -> Any:
        # While our model is thinking, another worker finishes the same email.
        if await documents(sessionmaker) == []:
            extraction = await one(sessionmaker, Extraction)
            deal = await one(sessionmaker, Deal)
            async with sessionmaker() as s, s.begin():
                s.add(
                    Document(
                        deal_id=deal.id,
                        kind="follow_up_email",
                        version=1,
                        extraction_id=extraction.id,
                        content={},
                        created_by="dealpilot",
                    )
                )
        return await complete(request)

    fake_llm.complete = slow_model  # type: ignore[method-assign]
    await settle(client, sessionmaker, worker)
    assert len(await documents(sessionmaker)) == 1


@pytest.mark.usefixtures("called")
async def test_extracting_a_call_again_does_not_skip_its_open_changes(
    worker: Worker,
    sessionmaker: Sessions,
    settings: Settings,
    fake_llm: FakeLlm,
    nothing_new: str,
) -> None:
    fake_llm.script(nothing_new)
    async with sessionmaker() as s, s.begin():
        call = (await s.execute(select(Interaction))).scalar_one()
        await jobs.enqueue(
            s,
            kind=EXTRACT_INTERACTION,
            payload={"interaction_id": str(call.id)},
            correlation_id="second look",
            max_attempts=settings.job_max_attempts,
        )
    await drain(worker)
    assert await documents(sessionmaker) == []  # seven changes from the first look are undecided


@pytest.mark.usefixtures("called")
@pytest.mark.parametrize(
    ("field", "value", "click", "step", "when"),
    [
        ("champion", "Markus Lenz", "reject", "Send ISO 27001 proposal", "4 December 2026"),
        ("next_step", "Call Markus", "approve", "Call Markus", None),  # the date was the old step's
    ],
)
async def test_a_change_found_while_the_email_is_written_is_decided_first(
    field: str,
    value: str,
    click: str,
    step: str,
    when: str | None,
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
) -> None:
    fake_llm.script(GOOD.model_dump_json())
    complete = fake_llm.complete
    found: list[ProposedChange] = []

    async def slow_model(request: Any) -> Any:
        # While our model is thinking, the same call is extracted again and yields a new change.
        if not found:
            first = await one(sessionmaker, Extraction)
            deal = await one(sessionmaker, Deal)
            async with sessionmaker() as s, s.begin():
                again = Extraction(
                    interaction_id=first.interaction_id,
                    version=2,
                    status="succeeded",
                    model="m",
                    prompt_version="p",
                    schema_version="s",
                )
                s.add(again)
                await s.flush()
                change = ProposedChange(
                    extraction_id=again.id,
                    deal_id=deal.id,
                    field=field,
                    old_value=getattr(deal, field),
                    new_value=value,
                    evidence_quote=value,
                    confidence=Decimal("0.5"),
                    risk="high",
                )
                s.add(change)
                found.append(change)
        return await complete(request)

    fake_llm.complete = slow_model  # type: ignore[method-assign]
    await settle(client, sessionmaker, worker)
    assert await documents(sessionmaker) == []
    unused = await one(sessionmaker, LlmCall, LlmCall.purpose == "follow_up")
    assert (unused.document_id, unused.extraction_id is not None) == (None, True)  # still paid for

    await slack_post(client, slack_click(click, str(found[0].id), OWNER))
    await drain(worker)
    [email] = await documents(sessionmaker)
    facts = EmailContent.model_validate(email.content).facts
    assert (facts["Agreed next step"], facts.get("When")) == (step, when)


@pytest.mark.usefixtures("called")
async def test_an_email_cannot_be_approved_after_a_newer_call(
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
    fake_slack: FakeSlack,
    nothing_new: str,
) -> None:
    await settle(client, sessionmaker, worker)
    [old] = await documents(sessionmaker)
    fake_llm.script(nothing_new)
    later = {"call_id": "rec_second", "started_at": "2026-12-08T09:00:00+01:00"}
    second_call = {**fixture_payload("brandt_discovery_call"), **later}
    await post_payload(client, second_call, key="k2")
    await drain(worker)
    await slack_post(client, slack_click(APPROVE, str(old.id), OWNER))
    assert [d.status for d in await documents(sessionmaker)] == ["superseded", "draft"]
    assert fake_slack.responses == ["There has been a newer call. It gets its own follow-up."]


@pytest.mark.usefixtures("called")
async def test_an_unreachable_model_still_leaves_an_email_to_review(
    client: AsyncClient,
    worker: Worker,
    sessionmaker: Sessions,
    fake_llm: FakeLlm,
    settings: Settings,
) -> None:
    fake_llm.script(ConnectionError("model host is down"))
    await settle(client, sessionmaker, worker)
    for _ in range(settings.job_max_attempts):
        await make_jobs_due(sessionmaker)
        await drain(worker)
    [email] = await documents(sessionmaker)
    assert (email.status, email.model) == ("draft", None)
    drafted = await one(sessionmaker, AuditLog, AuditLog.action == "document.drafted")
    assert "model host is down" in drafted.context["model_problem"]


@pytest.mark.usefixtures("called")
async def test_approving_while_the_slack_message_is_being_posted(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    post = fake_slack.post_message

    async def slow_post(channel: str, text: str, blocks: list[dict[str, Any]]) -> tuple[str, str]:
        sent = await post(channel, text, blocks)
        if text.startswith("Follow-up"):  # approved in the terminal before Slack has answered
            [email] = await documents(sessionmaker)
            await slack_post(client, slack_click(APPROVE, str(email.id), OWNER))
        return sent

    fake_slack.post_message = slow_post  # type: ignore[method-assign]
    await settle(client, sessionmaker, worker)
    [email] = await documents(sessionmaker)
    assert (email.status, email.slack_ts is not None) == ("approved", True)
    assert "Approved by" in str(fake_slack.updates[-1]["blocks"])  # no buttons left behind


@pytest.mark.usefixtures("called")
async def test_an_approved_email_is_final(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    await settle(client, sessionmaker, worker)  # the model answers nonsense here...
    [email] = await documents(sessionmaker)
    assert email.model is None  # ...so code wrote it, and there is something to decide
    await slack_post(client, slack_click(APPROVE, str(email.id), OWNER))
    await drain(worker)
    [email] = await documents(sessionmaker)
    assert (email.status, email.decided_by) == ("approved", OWNER)
    assert "Approved by" in str(fake_slack.updates[-1]["blocks"])

    await slack_post(client, slack_click(REJECT, str(email.id), OWNER, trigger="too-late"))
    assert (await documents(sessionmaker))[0].status == "approved"
    with pytest.raises(DBAPIError, match="append-only"):  # not even by hand
        async with sessionmaker() as s, s.begin():
            await s.execute(text("UPDATE documents SET content = '{}'"))


@pytest.mark.usefixtures("called")
async def test_a_rep_can_change_the_email_before_approving(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    await settle(client, sessionmaker, worker)
    [email] = await documents(sessionmaker)
    await slack_post(client, slack_click(EDIT, str(email.id), OWNER))
    assert fake_slack.views[-1]["callback_id"] == EDIT_CALLBACK

    def typed(subject: str, body: str, trigger: str) -> dict[str, Any]:
        return {
            "type": "view_submission",
            "trigger_id": trigger,
            "user": {"id": OWNER},
            "view": {
                "callback_id": EDIT_CALLBACK,
                "private_metadata": str(email.id),
                "state": {
                    "values": {
                        SUBJECT: {"input": {"value": subject}},
                        BODY: {"input": {"value": body}},
                    }
                },
            },
        }

    refused = await slack_post(client, typed("Two\nlines", "Text", "t1"))
    assert SUBJECT in refused.json()["errors"]
    done = await slack_post(client, typed("See you Friday", "Hi Katrin, it costs €5.", "t2"))
    assert done.json() == {"response_action": "clear"}
    [email] = await documents(sessionmaker)
    content = EmailContent.model_validate(email.content)
    assert (email.status, content.subject, content.body) == (
        "approved",
        "See you Friday",
        "Hi Katrin, it costs €5.",  # a person may write what the model may not
    )
    assert len(content.to) == 2  # the recipients stay


# --- proposal ---------------------------------------------------------------------------


@pytest.mark.usefixtures("sized")
async def test_approving_a_proposal_takes_its_total_to_hubspot(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    settings: Settings,
    fake_crm: FakeCrm,
    fake_slack: FakeSlack,
) -> None:
    proposal = await draft(sessionmaker, settings, include_audit=True)
    await drain(worker)
    assert fake_slack.posts[-1]["text"].startswith("Proposal for Brandt")
    content = ProposalContent.model_validate(proposal.content)
    assert content.quote.total_cents == 26_500_00
    assert content.prepared_for is not None
    assert (content.prepared_for.name, content.prepared_by.name) == ("Katrin Vogel", "Jonas Weber")
    assert content.valid_until == TODAY + timedelta(days=30)
    assert (await one(sessionmaker, Deal)).amount_cents is None  # a draft changes nothing

    await slack_post(client, slack_click(APPROVE, str(proposal.id), OWNER))
    await drain(worker)
    await drain_relay(relay)
    [stored] = await documents(sessionmaker)
    assert stored.status == "approved"
    assert stored.pdf == proposal.pdf  # exactly what was drafted and looked at
    assert stored.pdf_sha256 == hashlib.sha256(stored.pdf or b"").hexdigest()
    deal = await one(sessionmaker, Deal)
    assert deal.amount_cents == 26_500_00
    _, in_hubspot = fake_crm.deal_for(deal.id)
    assert in_hubspot["amount"] == "26500.00"
    event = await one(
        sessionmaker, OutboxEvent, OutboxEvent.payload["field"].astext == "amount_cents"
    )
    assert (event.payload["old"], event.payload["value"], event.status) == (
        None,
        26_500_00,
        "delivered",
    )


@pytest.mark.usefixtures("sized")
async def test_a_large_discount_needs_an_admin(
    admin: AsyncClient, sessionmaker: Sessions, settings: Settings, fake_slack: FakeSlack
) -> None:
    proposal = await draft(sessionmaker, settings, discount_percent=15)
    await slack_post(admin, slack_click(APPROVE, str(proposal.id), OWNER))
    [stored] = await documents(sessionmaker)
    assert stored.status == "draft"  # the rep asked, nothing happened
    assert fake_slack.responses == [
        "This discount is more than a rep can approve. Ask a DealPilot admin."
    ]
    refused = await one(sessionmaker, AuditLog, AuditLog.action == "document.decision_refused")
    assert refused.actor_id == OWNER

    await slack_post(admin, slack_click(APPROVE, str(proposal.id), ADMIN))
    [stored] = await documents(sessionmaker)
    assert (stored.status, stored.decided_by) == ("approved", ADMIN)


@pytest.mark.usefixtures("sized")
async def test_a_proposal_for_an_admin_is_sent_to_an_admin(
    sessionmaker: Sessions, settings: Settings, fake_llm: FakeLlm, fake_slack: FakeSlack
) -> None:
    with_admin = settings.model_copy(update={"slack_admin_user_ids": [ADMIN]})
    worker = Worker(sessionmaker, with_admin, build_handlers(fake_llm, fake_slack, None))
    await draft(sessionmaker, with_admin, discount_percent=10)
    await drain(worker)
    await draft(sessionmaker, with_admin, discount_percent=11)
    await drain(worker)
    assert [p["channel"] for p in fake_slack.posts[-2:]] == [OWNER, ADMIN]


@pytest.mark.usefixtures("sized")
async def test_an_amount_changed_in_hubspot_since_the_draft_is_not_overwritten(
    client: AsyncClient, sessionmaker: Sessions, settings: Settings
) -> None:
    proposal = await draft(sessionmaker, settings)
    deal = await one(sessionmaker, Deal)
    async with sessionmaker() as s, s.begin():  # what the webhook job records for such an edit
        audit.record(
            s,
            actor_type="human_crm",
            actor_id="userId:1",
            action="crm.edit",
            entity_type="deal",
            entity_id=deal.id,
            field="amount_cents",
            new=10_000_00,
            occurred_at=datetime.now(UTC) + timedelta(seconds=1),
        )
    await slack_post(client, slack_click(APPROVE, str(proposal.id), OWNER))
    assert (await documents(sessionmaker))[0].status == "superseded"
    assert (await one(sessionmaker, Deal)).amount_cents is None


@pytest.mark.usefixtures("sized")
@pytest.mark.parametrize(
    ("hours_ago", "amount"),
    [
        (1, 26_500_00),  # cleared before the approval, but we only hear of it now
        (0, None),  # cleared after the approval: the person's edit is the newer one
    ],
)
async def test_an_approved_amount_stands_unless_a_person_edits_it_afterwards(
    hours_ago: int,
    amount: int | None,
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    settings: Settings,
    fake_crm: FakeCrm,
) -> None:
    await drain_relay(relay)  # the deal is in HubSpot, without an amount
    proposal = await draft(sessionmaker, settings, include_audit=True)
    await slack_post(client, slack_click(APPROVE, str(proposal.id), OWNER))  # queued: None -> total
    deal = await one(sessionmaker, Deal)
    assert deal.amount_cents == 26_500_00

    # A price has no call to compare the edit with, so the approval's own time counts.
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    fake_crm.edit(deal.hubspot_deal_id, "amount", "", at=when)
    await hubspot_post(client, [hubspot_change(deal.hubspot_deal_id, "amount", "")])
    await drain(worker)
    assert (await one(sessionmaker, Deal)).amount_cents == amount

    await drain_relay(relay)
    in_hubspot = fake_crm.deals[deal.hubspot_deal_id]["amount"]
    assert in_hubspot == ("26500.00" if amount else "")


@pytest.mark.usefixtures("sized")
async def test_an_approval_counts_from_when_it_is_made_not_from_when_it_had_to_wait(
    client: AsyncClient,
    worker: Worker,
    relay: OutboxRelay,
    sessionmaker: Sessions,
    settings: Settings,
    fake_crm: FakeCrm,
) -> None:
    await drain_relay(relay)  # the deal is in HubSpot, without an amount
    proposal = await draft(sessionmaker, settings, include_audit=True)
    hubspot_id = (await one(sessionmaker, Deal)).hubspot_deal_id
    async with sessionmaker() as busy, busy.begin():
        await busy.execute(select(Deal).with_for_update())
        click = slack_post(client, slack_click(APPROVE, str(proposal.id), OWNER))
        approval = asyncio.create_task(click)
        await asyncio.wait([approval], timeout=0.5)
        assert not approval.done()  # it waits for its turn on this deal
        fake_crm.edit(hubspot_id, "amount", "")  # a person clears the field before it goes on
    assert (await approval).status_code == 200

    await hubspot_post(client, [hubspot_change(hubspot_id, "amount", "")])
    await drain(worker)
    assert (await one(sessionmaker, Deal)).amount_cents == 26_500_00


@pytest.mark.usefixtures("sized")
async def test_only_the_owner_or_an_admin_decides(
    client: AsyncClient, sessionmaker: Sessions, settings: Settings
) -> None:
    proposal = await draft(sessionmaker, settings)
    await slack_post(client, slack_click(APPROVE, str(proposal.id), "USTRANGER"))
    assert (await documents(sessionmaker))[0].status == "draft"
    assert (await one(sessionmaker, Deal)).amount_cents is None


@pytest.mark.usefixtures("sized")
@pytest.mark.parametrize(
    ("change", "today"),
    [
        (update(Deal).values(frameworks=["gdpr", "iso27001"]), TODAY),
        (update(Account).values(employee_count=300), TODAY),
        (update(Account).values(employee_count=None), TODAY),  # can't be priced at all now
        (update(Deal).values(compelling_event_date=date(2027, 3, 31)), TODAY),  # on the PDF
        (None, TODAY - timedelta(days=31)),  # drafted a month ago
    ],
)
async def test_a_proposal_that_no_longer_fits_the_deal_cannot_be_approved(
    change: Any,
    today: date,
    client: AsyncClient,
    sessionmaker: Sessions,
    settings: Settings,
    fake_slack: FakeSlack,
) -> None:
    proposal = await draft(sessionmaker, settings, today=today)
    if change is not None:
        async with sessionmaker() as s, s.begin():
            await s.execute(change)
    await slack_post(client, slack_click(APPROVE, str(proposal.id), OWNER))
    assert (await documents(sessionmaker))[0].status == "superseded"
    assert (await one(sessionmaker, Deal)).amount_cents is None
    assert "Draft a new one" in fake_slack.responses[-1]


@pytest.mark.usefixtures("sized")
async def test_a_new_draft_replaces_the_open_one(
    worker: Worker, sessionmaker: Sessions, settings: Settings, fake_slack: FakeSlack
) -> None:
    await draft(sessionmaker, settings)
    await drain(worker)
    await draft(sessionmaker, settings, years=2)
    await drain(worker)
    first, second = await documents(sessionmaker)
    assert [(d.version, d.status) for d in (first, second)] == [(1, "superseded"), (2, "draft")]
    last_look = {update["ts"]: str(update["blocks"]) for update in fake_slack.updates}
    assert "Out of date" in last_look[first.slack_ts or ""]
    assert "Approve" in last_look[second.slack_ts or ""]


@pytest.mark.usefixtures("called")
async def test_what_is_missing_is_said_instead_of_guessed(
    sessionmaker: Sessions, settings: Settings
) -> None:
    with pytest.raises(DraftError, match="number of employees is not known"):
        await draft(sessionmaker, settings)
    async with sessionmaker() as s, s.begin():
        await s.execute(update(Account).values(employee_count=140, name="Łódź Transport"))
    with pytest.raises(DraftError, match="no letter for: Ł ź"):
        await draft(sessionmaker, settings)
    assert await documents(sessionmaker) == []
