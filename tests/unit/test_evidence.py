import pytest

from dealpilot.agents.evidence import check_quote, normalize, verify_evidence
from dealpilot.agents.schema import DealInsights
from tests.conftest import FIXTURES_DIR
from tests.fakes import brandt_insights
from tests.unit.test_schemas import load

TRANSCRIPT = normalize("Katrin Vogel: Honestly? Excel. We have a few policies in Word from 2019.")


@pytest.mark.parametrize(
    "quote",
    [
        "We have a few policies in Word",
        "we HAVE a few   policies\nin word",  # case and whitespace
        "\u201cWe have a few policies in Word\u201d",  # surrounding typographic quotes
        "Katrin Vogel: We have a few policies in Word",  # leading speaker label
        "Katrin Vogel: Honestly? Excel. We have",  # label that really is in the text
    ],
)
def test_valid_quotes(quote: str) -> None:
    assert check_quote(quote, TRANSCRIPT) is None


@pytest.mark.parametrize(
    ("quote", "reason"),
    [
        ("We have many policies in Word", "not_found"),  # paraphrase
        ("Excel...policies in Word", "ellipsis"),
        ("Excel\u2026 policies in Word", "ellipsis"),
        ("Excel.", "too_short"),
        ("Katrin Vogel", "too_short"),  # a name is not evidence (seen from a local model)
        ("We have a few policies in Word " * 15, "too_long"),
    ],
)
def test_invalid_quotes(quote: str, reason: str) -> None:
    assert check_quote(quote, TRANSCRIPT) == reason


def test_known_limit_words_are_checked_not_who_said_them() -> None:
    # A wrong speaker label is stripped and the words still match. Attribution (who said
    # it) is not verified here; the eval measures stakeholder attribution separately.
    assert check_quote("Markus Lenz: We have a few policies in Word", TRANSCRIPT) is None


def test_typographic_characters_match_ascii() -> None:
    transcript = normalize("Jonas: we\u2019ll send it \u2013 promise")
    assert check_quote("we'll send it - promise", transcript) is None


def test_hand_written_insights_have_only_real_quotes() -> None:
    insights = DealInsights.model_validate(brandt_insights())
    content = _brandt_content()
    cleaned, dropped = verify_evidence(insights, content)
    assert dropped == []
    assert cleaned == insights


def test_fabricated_facts_are_dropped_and_reported() -> None:
    data = brandt_insights()
    data["competitors"].append(
        {"value": "Vanta", "confidence": 0.9, "quote": "we are also evaluating Vanta"}
    )
    data["budget"]["quote"] = "we have fifty thousand euros"
    data["meddpicc"]["champion"] = {
        "value": "Katrin", "confidence": 0.6, "quote": "Katrin will champion this internally"
    }  # fmt: skip

    cleaned, dropped = verify_evidence(DealInsights.model_validate(data), _brandt_content())

    assert [c.value for c in cleaned.competitors] == ["Certivo"]
    assert cleaned.budget is None
    assert cleaned.meddpicc.champion is None
    assert cleaned.meddpicc.economic_buyer is not None  # untouched
    assert {(d.path, d.reason) for d in dropped} == {
        ("competitors[1]", "not_found"),
        ("budget", "not_found"),
        ("meddpicc.champion", "not_found"),
    }


def _brandt_content() -> str:
    from dealpilot.ingestion.schemas import CallCompleted, call_to_draft

    assert FIXTURES_DIR.exists()
    return call_to_draft(CallCompleted.model_validate_json(load("brandt_discovery_call"))).content


def test_one_weak_quote_drops_one_fact_not_the_whole_answer() -> None:
    # Seen live: a local model quoted just "Certivo". The answer must still validate,
    # and only that competitor is dropped.
    data = brandt_insights()
    data["competitors"][0]["quote"] = "Certivo"
    insights = DealInsights.model_validate(data)
    cleaned, dropped = verify_evidence(insights, _brandt_content())
    assert cleaned.competitors == []
    assert cleaned.budget is not None
    assert [(d.path, d.reason) for d in dropped] == [("competitors[0]", "too_short")]
