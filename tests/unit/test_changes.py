from datetime import date
from typing import Any

import pytest

from dealpilot.agents.schema import DealInsights
from dealpilot.changes.diff import FieldChange, candidates, diff
from dealpilot.changes.fields import FIELDS
from dealpilot.changes.policy import assess
from tests.fakes import brandt_insights

EMPTY_DEAL: dict[str, Any] = {name: spec.to_json(None) for name, spec in FIELDS.items()} | {
    "stage": "discovery"
}


def insights(**overrides: Any) -> DealInsights:
    return DealInsights.model_validate(brandt_insights() | overrides)


def by_field(changes: list[FieldChange]) -> dict[str, FieldChange]:
    return {c.field: c for c in changes}


def test_empty_deal_gets_a_change_per_extracted_fact() -> None:
    changes = by_field(diff(EMPTY_DEAL, insights()))
    assert changes["frameworks"].new == ["iso27001"]
    assert changes["compelling_event_date"].new == "2027-06-30"
    assert changes["budget_min_eur"].new == 25000
    assert changes["budget_max_eur"].new == 30000
    assert changes["competitors"].new == ["Certivo"]
    assert changes["economic_buyer"].new.startswith("Markus Lenz")
    assert changes["next_step"].new == "Send ISO 27001 proposal"
    assert changes["next_step_date"].new == "2026-12-04"
    assert changes["stage"].new == "demo"
    # Every change carries the evidence that produced it.
    assert changes["budget_max_eur"].quote.startswith("we earmarked")
    assert all(c.quote for c in changes.values())


def test_no_change_when_the_deal_already_says_so() -> None:
    current = EMPTY_DEAL | {
        "frameworks": ["iso27001"],
        "budget_min_eur": 25000,
        "next_step": "  send ISO 27001 PROPOSAL ",  # case/whitespace differences don't count
    }
    changes = by_field(diff(current, insights()))
    assert "frameworks" not in changes
    assert "budget_min_eur" not in changes
    assert "next_step" not in changes
    assert "budget_max_eur" in changes


def test_sets_only_grow() -> None:
    current = EMPTY_DEAL | {"competitors": ["AuditFlow"], "frameworks": ["tisax"]}
    changes = by_field(diff(current, insights()))
    assert changes["competitors"].old == ["AuditFlow"]
    assert changes["competitors"].new == ["AuditFlow", "Certivo"]
    assert changes["frameworks"].new == ["iso27001", "tisax"]

    # A call that doesn't mention a competitor never removes it.
    no_comp = insights(competitors=[], frameworks=[])
    assert "competitors" not in by_field(diff(current, no_comp))


def test_set_comparison_ignores_case() -> None:
    current = EMPTY_DEAL | {"competitors": ["certivo"]}
    assert "competitors" not in by_field(diff(current, insights()))


@pytest.mark.parametrize(
    ("current_stage", "proposed"),
    [("discovery", True), ("demo", False), ("proposal", False), ("closed_lost", False)],
)
def test_stage_only_moves_forward_and_never_on_closed_deals(
    current_stage: str, proposed: bool
) -> None:
    changes = by_field(diff(EMPTY_DEAL | {"stage": current_stage}, insights()))
    assert ("stage" in changes) is proposed


def test_next_step_is_the_soonest_dated_commitment() -> None:
    data = brandt_insights()
    later = dict(data["next_steps"][0])
    later["value"] = later["value"] | {"action": "Later step", "due_date": "2027-01-15"}
    data["next_steps"] = [later, *data["next_steps"]]
    changes = by_field(diff(EMPTY_DEAL, DealInsights.model_validate(data)))
    assert changes["next_step"].new == "Send ISO 27001 proposal"


def test_missing_facts_propose_nothing() -> None:
    empty = DealInsights.model_validate(
        {
            "pain_points": [], "frameworks": [], "compelling_event": None, "budget": None,
            "stakeholders": [], "objections": [], "competitors": [], "next_steps": [],
            "stage_suggestion": None,
            "meddpicc": dict.fromkeys(
                ["metrics", "economic_buyer", "decision_criteria", "decision_process",
                 "paper_process", "identified_pain", "champion"]),
        }
    )  # fmt: skip
    assert candidates(empty) == []
    assert diff(EMPTY_DEAL, empty) == []


# --- policy -------------------------------------------------------------------------------


def change(field: str, old: Any, new: Any, confidence: float = 0.95) -> FieldChange:
    return FieldChange(field, old, new, "some quote here", confidence)


@pytest.mark.parametrize(
    ("ch", "risk", "auto"),
    [
        (change("next_step", None, "Send proposal"), "low", True),  # fills empty field
        (change("next_step", "Old step", "New step"), "high", False),  # replaces
        (change("competitors", ["A"], ["A", "B"]), "low", True),  # adds to a set
        (change("next_step", None, "x", confidence=0.6), "low", False),  # not confident enough
        (change("stage", "discovery", "demo"), "high", False),  # always reviewed
        (change("budget_max_eur", None, 30000), "high", False),  # always reviewed
        (change("economic_buyer", None, "Markus"), "high", False),  # always reviewed
        # Dates too: a model gets them wrong as confidently as right (ADR-010).
        (change("compelling_event_date", None, "2027-03-31"), "high", False),
        (change("next_step_date", None, "2026-12-04"), "high", False),
    ],
)
def test_policy(ch: FieldChange, risk: str, auto: bool) -> None:
    result = assess(ch, auto_apply_enabled=True, min_confidence=0.85)
    assert (result.risk, result.auto_apply) == (risk, auto)


def test_policy_can_be_switched_off() -> None:
    result = assess(change("next_step", None, "x"), auto_apply_enabled=False, min_confidence=0.0)
    assert result.auto_apply is False


# --- fields ---------------------------------------------------------------------------------


def test_json_round_trip() -> None:
    assert FIELDS["next_step_date"].to_json(date(2027, 1, 5)) == "2027-01-05"
    assert FIELDS["next_step_date"].from_json("2027-01-05") == date(2027, 1, 5)
    assert FIELDS["competitors"].to_json(["b", "a"]) == ["a", "b"]
    assert FIELDS["competitors"].to_json(None) == []


@pytest.mark.parametrize(
    ("field", "typed", "parsed"),
    [
        ("budget_max_eur", "30,000 €", 30000),
        ("next_step_date", " 2027-03-31 ", "2027-03-31"),
        ("frameworks", "soc2, iso27001", ["iso27001", "soc2"]),
        ("stage", "proposal", "proposal"),
        ("next_step", "  Call the CFO  ", "Call the CFO"),
        ("next_step", "", None),
    ],
)
def test_edit_input_is_parsed(field: str, typed: str, parsed: Any) -> None:
    assert FIELDS[field].parse_input(typed) == parsed


@pytest.mark.parametrize(
    ("field", "typed", "message"),
    [
        ("budget_max_eur", "about thirty k", "whole number"),
        ("next_step_date", "next friday", "date like"),
        ("frameworks", "iso27001, pci", "Unknown: pci"),
        ("stage", "won", "one of"),
        ("next_step", "x" * 3_001, "at most 3,000 characters"),
        ("stage", "", "one of"),  # every deal has a stage
        ("budget_max_eur", "30000000000", "at most 1,000,000,000"),
        ("budget_max_eur", "9" * 3_000, "at most 1,000,000,000"),
        ("next_step", "a\x00b", "isn't text"),
        ("next_step", "a\ud800b", "isn't text"),
    ],
)
def test_bad_edit_input_explains_itself(field: str, typed: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        FIELDS[field].parse_input(typed)


def test_render() -> None:
    assert FIELDS["budget_max_eur"].render(30000) == "€30,000"
    assert FIELDS["competitors"].render([]) == "(empty)"
