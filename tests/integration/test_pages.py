"""The pages, clicked through as a browser would: log in, read, decide, download, log out."""

import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, update

from dealpilot.agents.llm import LlmPermanentError
from dealpilot.api.app import create_app
from dealpilot.core.config import Settings
from dealpilot.db.models import (
    AccessToken,
    Approval,
    AuditLog,
    Base,
    Deal,
    Document,
    Extraction,
    Interaction,
    Job,
    OutboxEvent,
    ProposedChange,
    RawEvent,
    User,
)
from dealpilot.documents.content import EmailContent
from dealpilot.web import pages
from dealpilot.web.login import COOKIE
from dealpilot.web.tokens import issue
from dealpilot.web.views import DealDetail, load_deal
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.queue import enqueue
from dealpilot.worker.runner import Worker
from tests.fakes import BRANDT_INSIGHTS, FakeLlm, FakeSlack
from tests.integration.helpers import Sessions, drain, fixture_payload, make_deal, post_payload

JONAS, LENA = "jonas.weber@complyco.example", "lena.hartmann@complyco.example"
HERE = "http://localhost"


@pytest.fixture
async def app(settings: Settings, called: None, fake_slack: FakeSlack) -> AsyncIterator[FastAPI]:
    app = create_app(settings, slack=fake_slack)
    yield app
    await app.state.engine.dispose()


def browser(app: FastAPI, address: str = HERE) -> AsyncClient:
    """It says where a form comes from and follows redirects, as browsers do."""
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=address,
        headers={"Accept": "text/html", "Origin": address},
        follow_redirects=True,
    )


async def token_for(sessions: Sessions, email: str) -> str:
    async with sessions() as s, s.begin():
        user = (await s.scalars(select(User).where(User.email == email))).one()
        return await issue(s, user, "personal", timedelta(days=1))


@pytest.fixture
async def jonas(app: FastAPI, sessionmaker: Sessions) -> AsyncIterator[AsyncClient]:
    """The browser of the Brandt deal's owner, logged in."""
    async with browser(app) as b:
        await b.post("/login", data={"token": await token_for(sessionmaker, JONAS)})
        yield b


@pytest.fixture
async def lena(app: FastAPI, sessionmaker: Sessions) -> AsyncIterator[AsyncClient]:
    """The browser of another rep, logged in."""
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Lena Hartmann", email=LENA))
    async with browser(app) as b:
        await b.post("/login", data={"token": await token_for(sessionmaker, LENA)})
        yield b


async def rows[M: Base](sessions: Sessions, model: type[M], *where: Any) -> list[M]:
    async with sessions() as s:
        return list(await s.scalars(select(model).where(*where)))


async def the_deal(sessions: Sessions) -> Deal:
    [deal] = await rows(sessions, Deal, Deal.name.like("Brandt%"))
    return deal


async def change(sessions: Sessions, field: str) -> ProposedChange:
    [found] = await rows(sessions, ProposedChange, ProposedChange.field == field)
    return found


def message(page: Response) -> str:
    """What the page says about the decision just made."""
    found = re.search(r'role="status">(.*?)</p>', page.text)
    assert found is not None
    return found.group(1).replace("&#39;", "'")


# --- login --------------------------------------------------------------------------------


async def test_the_login_swaps_a_token_for_a_session(app: FastAPI, sessionmaker: Sessions) -> None:
    deal = await the_deal(sessionmaker)
    async with browser(app) as b:
        asked = await b.get(f"/deals/{deal.id}")
        assert asked.url.path == "/login"
        back = f'name="next" value="/deals/{deal.id}"'
        assert back in asked.text

        refused = await b.post("/login", data={"token": "dp_guess", "next": f"/deals/{deal.id}"})
        assert refused.status_code == 403
        assert "doesn&#39;t work" in refused.text or "doesn't work" in refused.text
        assert back in refused.text
        assert not b.cookies

        personal = await token_for(sessionmaker, JONAS)
        page = await b.post("/login", data={"token": f" {personal} ", "next": f"/deals/{deal.id}"})
        assert page.url.path == f"/deals/{deal.id}"
        cookie = page.history[0].headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=lax" in cookie
        assert "Max-Age=43200" in cookie
        assert b.cookies[COOKIE] != personal
        for name in ("Cache-Control", "Content-Security-Policy", "X-Frame-Options"):
            assert name in page.headers

        session = b.cookies[COOKIE]
        assert (await b.post("/logout")).url.path == "/login"
        b.cookies.set(COOKIE, session)  # a copy of the old cookie is worth nothing now
        assert (await b.get("/deals")).url.path == "/login"
        b.cookies.set(COOKIE, personal)  # and a personal token is no session
        assert (await b.get("/deals")).url.path == "/login"

        b.cookies.clear()
        elsewhere = await b.post("/login", data={"token": personal, "next": "//evil.example/deals"})
        assert (elsewhere.url.host, elsewhere.url.path) == ("localhost", "/deals")
    kinds = [t.kind for t in await rows(sessionmaker, AccessToken)]
    assert sorted(kinds) == ["personal", "session", "session"]
    logins = await rows(sessionmaker, AuditLog, AuditLog.action == "web.login")
    assert {(a.actor_type, a.actor_id) for a in logins} == {("human_web", JONAS)}


async def test_the_cookie_is_only_sent_over_https(app: FastAPI, sessionmaker: Sessions) -> None:
    async with browser(app, "https://dealpilot.example") as b:
        page = await b.post("/login", data={"token": await token_for(sessionmaker, JONAS)})
        assert "Secure" in page.history[0].headers["set-cookie"]
        assert page.url.path == "/deals"


async def test_a_form_from_somewhere_else_is_refused(
    jonas: AsyncClient, sessionmaker: Sessions
) -> None:
    stage = await change(sessionmaker, "stage")
    for origin in ("https://evil.example", "http://localhost:9999", "null", ""):
        response = await jonas.post(
            f"/changes/{stage.id}/decision",
            data={"decision": "approve"},
            headers={"Origin": origin},
        )
        assert response.status_code == 403
    assert (await jonas.post("/logout", headers={"Origin": "null"})).status_code == 403
    assert (await the_deal(sessionmaker)).stage == "discovery"


# --- deals and decisions --------------------------------------------------------------------


async def test_the_list_starts_with_what_waits_for_you(
    jonas: AsyncClient, lena: AsyncClient, sessionmaker: Sessions
) -> None:
    [lenas_id] = [u.id for u in await rows(sessionmaker, User, User.email == LENA)]
    await make_deal(sessionmaker, "Aalto")
    theirs = await make_deal(sessionmaker, "Zander", owner_id=lenas_id)
    async with sessionmaker() as s, s.begin():
        extraction = (await s.scalars(select(Extraction))).one()
        s.add(_proposal(extraction.id, theirs, "metrics", "x"))

    def names(page: Response) -> list[str]:
        """The headings in the list, and the first word of each deal."""
        found = r'scope="rowgroup"[^>]*>([^<]+)|<a href="/deals/[^"]*">(\w+)'
        return [heading or deal for heading, deal in re.findall(found, page.text)]

    marked = '<span class="waits">{} waiting</span>'
    his = await jonas.get("/")
    assert names(his) == [
        "Waiting for you", "Brandt", "Waiting for others", "Zander", "Everything else", "Aalto",
    ]  # fmt: skip
    assert marked.format(7) in his.text
    assert marked.format(1) not in his.text  # somebody else's, so not his to decide
    hers = await lena.get("/deals")
    assert names(hers) == [
        "Waiting for you", "Zander", "Waiting for others", "Brandt", "Everything else", "Aalto",
    ]  # fmt: skip
    assert marked.format(1) in hers.text
    assert "There are no more deals." in (await jonas.get("/deals?page=2")).text


async def test_the_words_stand_next_to_the_change(
    jonas: AsyncClient, sessionmaker: Sessions
) -> None:
    deal, budget = await the_deal(sessionmaker), await change(sessionmaker, "budget_max_eur")
    page = (await jonas.get(f"/deals/{deal.id}")).text
    assert "7 changes wait for you" in page
    marked = re.findall(r'<mark class="open">(.*?)</mark>', page)
    assert budget.evidence_quote in marked
    [turn] = [t for t in page.split('<div class="row turn') if f'id="words-{budget.id}"' in t]
    assert f'id="change-{budget.id}"' in turn
    assert f'href="#words-{budget.id}"' in turn


async def test_deciding_one_change_after_the_other(
    jonas: AsyncClient, worker: Worker, sessionmaker: Sessions, fake_slack: FakeSlack
) -> None:
    budget, stage = [await change(sessionmaker, f) for f in ("budget_max_eur", "stage")]

    refused = await jonas.post(
        f"/changes/{budget.id}/decision", data={"decision": "edit", "value": "about thirty k"}
    )
    assert refused.status_code == 422
    assert "Use a whole number of euros, like 25000." in refused.text
    assert 'value="about thirty k" aria-invalid="true"' in refused.text
    assert (await the_deal(sessionmaker)).budget_max_eur is None

    edited = await jonas.post(
        f"/changes/{budget.id}/decision", data={"decision": "edit", "value": " 28,000 "}
    )
    assert message(edited).startswith("Applied as you wrote it.")
    assert edited.url.fragment == f"change-{budget.id}"  # still at the words it was about
    assert "6 changes wait for you" in edited.text
    rejected = await jonas.post(f"/changes/{stage.id}/decision", data={"decision": "reject"})
    assert message(rejected) == "Rejected. Nothing changes in the CRM."
    again = await jonas.post(f"/changes/{stage.id}/decision", data={"decision": "approve"})
    assert message(again).startswith("Somebody had already decided this")

    deal = await the_deal(sessionmaker)
    assert (deal.budget_max_eur, deal.stage) == (28000, "discovery")
    approval = (await rows(sessionmaker, Approval, Approval.proposed_change_id == budget.id))[0]
    assert (approval.decision, approval.actor_type, approval.actor_id) == (
        "edit",
        "human_web",
        JONAS,
    )
    await drain(worker)
    assert f"Edited and applied by {JONAS}" in str(fake_slack.updates[-1]["blocks"])
    history = (await jonas.get(f"/deals/{deal.id}")).text
    assert "Jonas Weber set Budget (max) to €28,000." in history


async def test_approve_all_means_all_that_were_on_the_page(
    jonas: AsyncClient, sessionmaker: Sessions
) -> None:
    deal = await the_deal(sessionmaker)
    page = (await jonas.get(f"/deals/{deal.id}")).text
    form = page.split("/approve-all")[1].split("</form>")[0]
    shown = re.findall(r'name="change" value="(.*?)"', form)
    [call] = re.findall(r'name="conversation" value="(.*?)"', form)
    assert len(shown) == 7

    async with sessionmaker() as s, s.begin():  # meanwhile: a change nobody has looked at yet...
        extraction = (await s.scalars(select(Extraction))).one()
        s.add(_proposal(extraction.id, deal.id, "champion", "Markus Lenz"))
        other = await make_deal(sessionmaker, "Aalto")  # ... and one of somebody else's deal
        foreign = _proposal(extraction.id, other, "metrics", "x")
        s.add(foreign)
    approved = await jonas.post(
        f"/deals/{deal.id}/approve-all",
        data={"conversation": call, "change": [*shown, str(foreign.id)]},
    )
    assert message(approved) == "Approved. The new values go to HubSpot next."
    waiting = await rows(sessionmaker, ProposedChange, ProposedChange.status == "pending")
    assert {c.field for c in waiting} == {"champion", "metrics"}
    assert (await the_deal(sessionmaker)).stage == "demo"

    again = await jonas.post(
        f"/deals/{deal.id}/approve-all", data={"conversation": call, "change": shown}
    )
    assert message(again).startswith("Not all were applied")
    nothing = await jonas.post(
        f"/deals/{deal.id}/approve-all",
        data={"conversation": call, "change": [str(uuid.uuid4())]},
    )
    assert nothing.status_code == 404


def _proposal(
    extraction_id: uuid.UUID, deal_id: uuid.UUID, field: str, value: str
) -> ProposedChange:
    return ProposedChange(
        extraction_id=extraction_id,
        deal_id=deal_id,
        field=field,
        old_value=None,
        new_value=value,
        evidence_quote="x",
        confidence=Decimal("0.5"),
        risk="high",
    )


async def test_the_latest_conversation_with_something_to_decide_opens(
    jonas: AsyncClient, sessionmaker: Sessions
) -> None:
    deal = await the_deal(sessionmaker)
    async with sessionmaker() as s, s.begin():
        first = (await s.scalars(select(Interaction))).one()
        event = RawEvent(
            source="call_recorder",
            idempotency_key="later",
            body=b"{}",
            body_sha256="x",
            headers={},
            correlation_id="c",
        )
        s.add(event)
        await s.flush()
        later = Interaction(
            raw_event_id=event.id,
            account_id=first.account_id,
            deal_id=deal.id,
            kind="call",
            source_ref="later",
            title="A later call",
            occurred_at=first.occurred_at + timedelta(days=7),
            participants=[],
            content="Katrin Vogel: Nothing new.",
        )
        s.add(later)
        await s.flush()
        s.add(
            Extraction(
                interaction_id=later.id, version=1, status="succeeded", model="m",
                prompt_version="p", schema_version="s",
            )
        )  # fmt: skip
    page = (await jonas.get(f"/deals/{deal.id}")).text
    assert "7 changes wait for you" in page  # the first call: the later one changed nothing
    assert "7 waiting" in page.split('aria-label="Conversations"')[1].split("</nav>")[0]
    page = (await jonas.get(f"/deals/{deal.id}?conversation={later.id}")).text
    assert "<h2>A later call</h2>" in page
    assert "Nothing to decide" in page


@pytest.mark.parametrize("answer", ["not JSON", LlmPermanentError("bad credentials")])
async def test_a_call_that_was_not_read_says_so(
    jonas: AsyncClient,
    client: AsyncClient,
    worker: Worker,
    fake_llm: FakeLlm,
    sessionmaker: Sessions,
    answer: str | Exception,
) -> None:
    """An answer nobody can use, or none at all. The first time, and when it is read again."""
    later = {"call_id": "later", "started_at": "2026-12-08T10:00:00+01:00"}
    await post_payload(client, fixture_payload("brandt_discovery_call") | later, key="k2")
    await worker.run_once()  # stored, and queued for the model
    [call] = await rows(sessionmaker, Interaction, Interaction.source_ref == "later")

    async def page() -> str:
        return (await jonas.get(f"/deals/{call.deal_id}?conversation={call.id}")).text

    async def requeue() -> None:  # what the command on the page does
        async with sessionmaker() as s, s.begin():
            payload = {"interaction_id": str(call.id)}
            await enqueue(
                s, kind=EXTRACT_INTERACTION, payload=payload, correlation_id="c", max_attempts=1
            )

    assert "<h2>This call is still being read</h2>" in await page()
    fake_llm.script(answer)
    await drain(worker)
    failed = await page()
    assert "<h2>This call couldn't be read</h2>" in failed
    assert re.findall(r"dealpilot extract requeue ([\w-]+)", failed) == [str(call.id)]

    await requeue()
    assert "<h2>This call is still being read</h2>" in await page()
    fake_llm.script(json.dumps(BRANDT_INSIGHTS))
    await drain(worker)
    read = await page()
    assert "<h2>7 changes wait for you</h2>" in read
    assert "extract requeue" not in read

    await requeue()
    again = await page()
    assert "This call is being read again." in again
    fake_llm.script(answer)
    await drain(worker)
    failed = await page()
    async with sessionmaker() as s, s.begin():  # an operator closes the dead job (runbook)
        await s.execute(update(Job).where(Job.status == "dead").values(status="succeeded"))
    for text in (failed, await page()):
        assert "The last attempt to read this call failed." in text
    for text in (again, failed):
        assert "<h2>7 changes wait for you</h2>" in text  # from the reading that worked


async def test_a_call_that_comes_in_while_the_page_loads(
    jonas: AsyncClient, sessionmaker: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def load(*args: Any) -> DealDetail:
        # The conversations are read first, so here they were read just before the call came in.
        return (await load_deal(*args)).model_copy(update={"conversations": []})

    monkeypatch.setattr(pages, "load_deal", load)
    page = await jonas.get(f"/deals/{(await the_deal(sessionmaker)).id}")
    assert page.status_code == 200
    assert "7 changes wait for you" in page.text


async def test_everybody_reads_but_only_the_owner_decides(
    lena: AsyncClient, sessionmaker: Sessions
) -> None:
    deal, stage = await the_deal(sessionmaker), await change(sessionmaker, "stage")
    page = (await lena.get(f"/deals/{deal.id}")).text
    assert "7 changes wait for Jonas Weber" in page
    assert "Only the deal&#39;s owner or an admin" in page or "Only the deal's owner" in page
    assert "/decision" not in page
    assert "/proposals" not in page
    for path, data in (
        (f"/changes/{stage.id}/decision", {"decision": "approve"}),
        (f"/deals/{deal.id}/approve-all", {"change": str(stage.id), "conversation": str(deal.id)}),
        (f"/deals/{deal.id}/proposals", {"years": "1"}),
    ):
        assert (await lena.post(path, data=data)).status_code == 403
    assert (await the_deal(sessionmaker)).stage == "discovery"
    refused = await rows(sessionmaker, AuditLog, AuditLog.action.endswith("_refused"))
    assert sorted((a.action, a.actor_id) for a in refused) == [
        ("change.decision_refused", LENA),
        ("change.decision_refused", LENA),
        ("proposal.draft_refused", LENA),
    ]


# --- documents ------------------------------------------------------------------------------


async def test_the_follow_up_from_draft_to_mail_app(
    jonas: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    deal = await the_deal(sessionmaker)
    waiting = await rows(sessionmaker, ProposedChange, ProposedChange.status == "pending")
    for one in waiting:
        await jonas.post(f"/changes/{one.id}/decision", data={"decision": "approve"})
    await drain(worker)
    [email] = await rows(sessionmaker, Document)
    assert "DealPilot doesn" in (await jonas.get(f"/deals/{deal.id}")).text
    assert (await jonas.get(f"/documents/{email.id}/file")).status_code == 404  # not yet approved

    decide = f"/documents/{email.id}/decision"
    refused = await jonas.post(decide, data={"decision": "edit", "subject": "", "body": "Hi <b>"})
    assert refused.status_code == 422
    assert "Write a subject, on one line." in refused.text
    assert "Hi &lt;b&gt;</textarea>" in refused.text  # what was typed is still there
    done = await jonas.post(
        decide, data={"decision": "edit", "subject": "Friday", "body": "Hi Katrin,\r\n\r\nJonas"}
    )
    assert message(done) == "Saved and approved. Download it and send it from your mail app."
    [email] = await rows(sessionmaker, Document)
    assert (email.status, email.decided_by) == ("approved", JONAS)
    assert EmailContent.model_validate(email.content).body == "Hi Katrin,\n\nJonas"
    file = await jonas.get(f"/documents/{email.id}/file")
    assert file.headers["Content-Type"].startswith("message/rfc822")
    assert file.headers["Content-Disposition"].startswith("attachment")
    assert b"Subject: Friday" in file.content
    assert message(await jonas.post(decide, data={"decision": "reject"})).startswith("Somebody")


async def test_every_open_email_can_be_decided(jonas: AsyncClient, sessionmaker: Sessions) -> None:
    deal = await the_deal(sessionmaker)
    [first] = await rows(sessionmaker, Extraction)
    person = {"name": "Katrin", "email": "k@brandt.example"}
    async with sessionmaker() as s, s.begin():
        second = Extraction(
            interaction_id=first.interaction_id, version=2, status="succeeded", model="m",
            prompt_version="p", schema_version="s",
        )  # fmt: skip
        s.add(second)
        await s.flush()
        for version, extraction in enumerate((first, second), start=1):
            content = EmailContent.model_validate(
                {"sender": person, "to": [person], "subject": f"Email {version}", "body": "Hi",
                 "facts": {}}
            )  # fmt: skip
            s.add(
                Document(
                    deal_id=deal.id, kind="follow_up_email", version=version,
                    extraction_id=extraction.id, content=content.model_dump(mode="json"),
                    created_by="dealpilot",
                )
            )  # fmt: skip
    page = (await jonas.get(f"/deals/{deal.id}")).text
    open_emails = await rows(sessionmaker, Document)
    assert len(open_emails) == 2
    for email in open_emails:
        assert f"/documents/{email.id}/decision" in page
        assert f'id="subject-{email.id}"' in page


@pytest.mark.usefixtures("sized")
async def test_a_proposal_from_draft_to_amount(jonas: AsyncClient, sessionmaker: Sessions) -> None:
    deal = await the_deal(sessionmaker)
    drafted = await jonas.post(
        f"/deals/{deal.id}/proposals", data={"years": "1", "audit": "true", "discount": "0"}
    )
    assert message(drafted).startswith("Drafted.")
    assert "€26,500.00" in drafted.text
    [proposal] = await rows(sessionmaker, Document)
    assert (proposal.created_by, proposal.status) == (JONAS, "draft")
    file = await jonas.get(f"/documents/{proposal.id}/file")
    assert file.content.startswith(b"%PDF")
    assert '-draft.pdf"' in file.headers["Content-Disposition"]

    decide = f"/documents/{proposal.id}/decision"
    assert (await jonas.post(decide, data={"decision": "edit"})).status_code == 404
    approved = await jonas.post(decide, data={"decision": "approve"})
    assert message(approved).startswith("Approved. Its total goes to HubSpot next")
    assert (await the_deal(sessionmaker)).amount_cents == 26_500_00
    [written] = await rows(sessionmaker, AuditLog, AuditLog.field == "amount_cents")
    assert (written.actor_type, written.actor_id) == ("human_web", JONAS)


@pytest.mark.usefixtures("sized")
async def test_a_discount_that_needs_an_admin(jonas: AsyncClient, sessionmaker: Sessions) -> None:
    deal = await the_deal(sessionmaker)
    drafted = await jonas.post(f"/deals/{deal.id}/proposals", data={"discount": "15"})
    assert "needs an admin" in drafted.text
    [proposal] = await rows(sessionmaker, Document)
    section = drafted.text.split('id="proposal"')[1]
    assert 'value="approve"' not in section
    asked = await jonas.post(f"/documents/{proposal.id}/decision", data={"decision": "approve"})
    assert message(asked).startswith("This discount is more than a rep can approve.")
    assert (await rows(sessionmaker, Document))[0].status == "draft"


async def test_what_a_proposal_lacks_is_said_at_the_form(
    jonas: AsyncClient, sessionmaker: Sessions
) -> None:
    deal = await the_deal(sessionmaker)
    refused = await jonas.post(
        f"/deals/{deal.id}/proposals", data={"years": "2", "audit": "true", "discount": "5"}
    )
    assert refused.status_code == 422
    assert "Not drafted: the company&#39;s number of employees is not known." in refused.text
    assert '<option value="2" selected>' in refused.text
    assert 'name="audit" value="true" checked' in refused.text
    assert await rows(sessionmaker, Document) == []


# --- status and errors ------------------------------------------------------------------------


async def test_the_status_page(jonas: AsyncClient, sessionmaker: Sessions) -> None:
    page = (await jonas.get("/status?days=30")).text
    assert "Nothing is stuck." in page
    assert "The last 30 days" in page
    assert re.search(r"<td>Budget \(max\)</td>", page)
    tables = re.findall(r'<div class="wide scroll"([^>]*)>', page)
    assert tables
    assert all('tabindex="0"' in attributes for attributes in tables)  # to scroll them by key
    async with sessionmaker() as s, s.begin():
        await s.execute(update(OutboxEvent).values(status="dead"))
    page = (await jonas.get("/status")).text
    assert "Needs attention" in page
    assert "3 change(s) for HubSpot are dead" in page
    assert "see <code>dealpilot outbox dead</code>" in page


async def test_people_get_a_page_and_programs_get_json(jonas: AsyncClient) -> None:
    for path, status, text in (
        ("/nowhere", 404, "There is nothing at this address."),
        (f"/deals/{uuid.uuid4()}", 404, "There is no such deal."),
        ("/deals/not-an-id", 422, "This address or form isn"),
    ):
        page = await jonas.get(path)
        assert page.status_code == status
        assert text in page.text
        assert page.headers["Content-Type"].startswith("text/html")
        answer = await jonas.get(path, headers={"Accept": "*/*"})
        assert (answer.status_code, "detail" in answer.json()) == (status, True)
