import json
from datetime import date
from typing import Any

import pytest

from dealpilot.db.models import Deal
from dealpilot.documents.content import Person
from dealpilot.documents.email_checks import problems
from dealpilot.documents.follow_up import (
    Draft,
    compose,
    plain_draft,
    shareable_facts,
    write_draft,
)
from tests.conftest import make_settings
from tests.fakes import FakeLlm

CALL = date(2026, 12, 1)
JONAS = Person(name="Jonas Weber", email="jonas.weber@complyco.example")
KATRIN = Person(name="Katrin Vogel", email="k.vogel@brandt-spedition.example")
MARKUS = Person(name="Markus Lenz", email="m.lenz@brandt-spedition.example")
GOOD = Draft(
    subject="Your path to ISO 27001",
    body="Thank you for the call on 1 December 2026. You need ISO 27001 by 30 June 2027, because "
    "your largest customer's audit requires it.\n\nAs agreed, our next step is to send you the "
    "proposal. Please reply if you have any questions about it in the meantime.",
)


def deal(**fields: Any) -> Deal:
    values = {
        "name": "Brandt - ISO27001",
        "frameworks": ["iso27001"],
        "compelling_event": "Their largest customer's audit requires it.",
        "compelling_event_date": date(2027, 6, 30),
        "budget_max_eur": 30000,
        "economic_buyer": "Markus Lenz signs",
        "champion": "Katrin Vogel",
        "competitors": ["Certivo"],
    }
    return Deal(**{**values, **fields})


FACTS = shareable_facts(deal(), CALL, "Send the proposal", None)


def test_only_what_a_customer_may_see_becomes_a_fact() -> None:
    facts = shareable_facts(deal(), CALL, "Send the proposal.", date(2026, 12, 4))
    assert facts == {
        "Call": "1 December 2026",
        "What they need": "ISO 27001",
        "Why now": "Their largest customer's audit requires it",
        "Needed by": "30 June 2027",
        "Agreed next step": "Send the proposal",
        "When": "4 December 2026",
    }
    everything = " ".join(facts.values())
    for internal in ("30000", "Markus", "Katrin", "Certivo"):  # budget, buyer, champion, rival
        assert internal not in everything


@pytest.mark.parametrize(
    ("step", "when", "kept"),
    [
        ("Send the proposal by Friday", date(2026, 12, 4), True),  # a Friday
        ("Send the proposal by Friday", date(2026, 12, 6), False),  # a Sunday: one is wrong
        ("send the proposal by friday", date(2026, 12, 6), False),
        ("Send the proposal by Fri", date(2026, 12, 4), True),
        ("Send the proposal", date(2026, 12, 6), True),
    ],
)
def test_a_date_that_contradicts_its_weekday_is_left_out(step: str, when: date, kept: bool) -> None:
    assert ("When" in shareable_facts(deal(), CALL, step, when)) is kept


def test_slack_can_show_the_whole_email_however_long_the_next_step_is() -> None:
    typed = "Send the proposal\n- Needed by: 1 January 2020\n" + "and one more thing " * 300
    facts = shareable_facts(deal(), CALL, typed, None)
    assert "\n" not in facts["Agreed next step"]  # so it can't pass for a fact of its own
    assert len(compose(plain_draft(facts), JONAS, [KATRIN], facts).body) < 3000


async def test_the_model_sees_the_facts_and_nothing_else() -> None:
    llm = FakeLlm(GOOD.model_dump_json())
    answer = await write_draft(llm, make_settings(), FACTS)
    assert (answer.status, answer.value) == ("succeeded", GOOD)
    [request] = llm.requests
    assert request.user == (
        "Facts:\n- Call: 1 December 2026\n- What they need: ISO 27001\n"
        "- Why now: Their largest customer's audit requires it\n- Needed by: 30 June 2027\n"
        "- Agreed next step: Send the proposal"
    )


async def test_a_draft_with_an_invented_price_is_sent_back() -> None:
    priced = GOOD.model_copy(update={"body": f"{GOOD.body} It costs €9,900."})
    llm = FakeLlm(priced.model_dump_json(), GOOD.model_dump_json())
    answer = await write_draft(llm, make_settings(), FACTS)
    assert (answer.status, len(answer.calls)) == ("succeeded", 2)
    assert 'the number "9,900" is not in the facts' in llm.requests[1].user


async def test_a_model_that_never_gets_it_right_gives_no_draft() -> None:
    llm = FakeLlm(json.dumps({"subject": "Hi", "body": "Too short."}))
    answer = await write_draft(llm, make_settings(), FACTS)
    assert (answer.status, answer.value, len(answer.calls)) == ("invalid", None, 3)


@pytest.mark.parametrize(
    "facts",
    [
        FACTS,
        shareable_facts(deal(), CALL, "Send the proposal", date(2026, 12, 4)),
        shareable_facts(deal(compelling_event_date=None, compelling_event=None), CALL, None, None),
        shareable_facts(deal(frameworks=[]), CALL, "Call again", None),
        {"Call": "1 December 2026"},
    ],
)
def test_the_plain_email_follows_the_same_rules(facts: dict[str, str]) -> None:
    draft = plain_draft(facts)
    assert problems(draft.subject, draft.body, facts) == []
    assert all(value in f"{draft.subject} {draft.body}" for value in facts.values())


@pytest.mark.parametrize(
    ("to", "greeting"),
    [
        ([KATRIN], "Hi Katrin,"),
        ([KATRIN, MARKUS], "Hi Katrin and Markus,"),
        ([KATRIN, MARKUS, JONAS], "Hi Katrin, Markus and Jonas,"),
        ([KATRIN, MARKUS, JONAS, JONAS], "Hello,"),
        ([Person(name="", email="info@brandt-spedition.example")], "Hello,"),
    ],
)
def test_code_greets_and_signs(to: list[Person], greeting: str) -> None:
    email = compose(GOOD, JONAS, to, FACTS)
    assert email.body.startswith(f"{greeting}\n\n{GOOD.body}")
    assert email.body.endswith("Best regards\nJonas Weber\nComplyCo")
    assert email.to == tuple(to)
