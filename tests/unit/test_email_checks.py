from datetime import date

import pytest

from dealpilot.documents.content import day
from dealpilot.documents.email_checks import problems

FACTS = {
    "Call": "1 December 2026",
    "What they need": "ISO 27001",
    "Why now": "Their largest customer's supplier audit requires it",
    "Needed by": "30 June 2027",
    "Agreed next step": "We send the ISO 27001 proposal by Friday",
}
SUBJECT = "Your path to ISO 27001"
BODY = (
    "Thank you for the call on 1 December 2026. You told us that your largest customer's "
    "supplier audit requires ISO 27001, and that you need it by 30 June 2027.\n\n"
    "As agreed, we will send you the ISO 27001 proposal by Friday, so that you can go through "
    "it with your colleagues."
)


def test_a_draft_that_only_uses_the_facts_passes() -> None:
    assert problems(SUBJECT, BODY, FACTS) == []


@pytest.mark.parametrize(
    ("added", "problem"),
    [
        ("It costs €26,500.", '"€" is money'),
        ("The subscription is 12000 a year.", 'the number "12000" is not in the facts'),
        ("We can offer you a discount.", '"discount" is money'),
        ("The first month is free.", '"free" is money'),
        ("We meet on 11 December 2026.", 'the date "11 December 2026" is not in the facts'),
        ("We meet on 1 june 2027.", 'the date "1 june 2027" is not in the facts'),
        ("We meet on 1 Jun 2027.", 'the date "1 Jun 2027" is not in the facts'),
        ("We meet on the 1st of June.", 'the date "1st of June" is not in the facts'),
        ("That covers 30 people.", 'the number "30" is not in the facts'),
        ("That is 27001 dollars.", '"dollars" is money'),
        ("The audit is in January.", 'the date "January" is not in the facts'),
        ("We meet on 1 June 2027.", 'the date "1 June 2027" is not in the facts'),
        ("We meet on June 1, 2027.", 'the date "June 1, 2027" is not in the facts'),
        ("It ends in June 2026.", 'the date "June 2026" is not in the facts'),
        ("Let's talk on Tuesday.", 'the day "Tuesday" is not in the facts'),
        ("Let's talk by tuesday.", 'the day "tuesday" is not in the facts'),
        ("Let's talk on Tue.", 'the day "Tue" is not in the facts'),
        ("You will have it tomorrow.", '"tomorrow" is a time'),
        ("We start within two weeks.", '"within two weeks" is a time'),
        ("We will also cover SOC 2.", '"SOC 2" is not in the facts'),
        ("It also covers ISO 9001.", 'the number "9001" is not in the facts'),
        ("Thank you for your time today.", '"today" is a time that is not in the facts: leave it'),
        ("We guarantee that you will pass.", '"guarantee" is a promise'),
        ("This ensures that you are on track.", '"ensures" is a promise'),
        ("See https://complyco.example.", '"https:" is a link'),
        ("Write to [name].", '"[" is a placeholder'),
        ("Best regards", "leave out the greeting and the sign-off"),
    ],
)
def test_what_the_facts_do_not_say_is_found(added: str, problem: str) -> None:
    found = problems(SUBJECT, f"{BODY} {added}", FACTS)
    assert any(problem in p for p in found), found


def test_a_word_is_fine_where_the_facts_use_it() -> None:
    facts = {**FACTS, "Agreed next step": "We send the pricing within two weeks"}
    body = BODY.replace("the ISO 27001 proposal by Friday", "the pricing within two weeks")
    assert problems(SUBJECT, body, facts) == []


@pytest.mark.parametrize(
    "same",
    [
        "So June 2027 is the goal, 30 June to be exact. The year 2027 is full.",
        "That is the 30th of June, or June 30th, 2027.",
        "You get it on friday, or Fri for short, well before Jun 2027.",
    ],
)
def test_the_same_date_in_other_words_is_fine(same: str) -> None:
    assert problems(SUBJECT, f"{BODY} {same}", FACTS) == []


def test_feel_free_is_not_a_price() -> None:
    assert problems(SUBJECT, f"{BODY} Please feel free to reply.", FACTS) == []


def test_may_is_a_month_only_next_to_a_number() -> None:
    assert problems(SUBJECT, f"{BODY} May I ask who should join?", FACTS) == []
    assert 'the date "30 May" is not in the facts' in problems(SUBJECT, f"{BODY} By 30 May.", FACTS)


def test_the_parts_code_adds_and_the_length_are_checked() -> None:
    assert problems(SUBJECT, f"Hi Katrin, {BODY}", FACTS) == [
        "leave out the greeting and the sign-off"
    ]
    assert problems(SUBJECT, "Thank you.", FACTS) == ["the body has 2 words; write 40 to 110"]
    for subject in ("", "Two\nlines", "Two\rlines"):
        assert problems(subject, BODY, FACTS) == ["the subject must be one line of at most 8 words"]


def test_dates_are_written_one_way() -> None:
    assert day(date(2027, 5, 3)) == "3 May 2027"
