"""The eval: asking (with a fake model), scoring and the results table."""

import csv
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from statistics import mean
from typing import Any

import anthropic
import httpx
import httpx2
import pytest

from dealpilot.agents.schema import DealInsights
from dealpilot.cli.evals import ANSWERS, load_calls, load_runs
from dealpilot.evals.answers import (
    Attempt,
    LabelledCall,
    SavedAnswer,
    answers_file,
    ask_missing,
    load_answers,
)
from dealpilot.evals.report import evaluate, explain, render
from dealpilot.evals.scoring import Fact, Score, label_facts, score
from tests.conftest import make_settings
from tests.fakes import FakeLlm, brandt_insights
from tests.unit.test_extractor import doc

VALID = json.dumps(brandt_insights())


def labelled(name: str) -> LabelledCall:
    return LabelledCall(name, doc(), DealInsights.model_validate(brandt_insights()), checked=False)


async def ask(
    llm: FakeLlm,
    path: Path,
    *names: str,
    rounds: int = 1,
    max_usd: str = "1",
    **settings: object,
) -> tuple[bool, list[str]]:
    said: list[str] = []
    complete = await ask_missing(
        [labelled(n) for n in names],
        llm,
        make_settings(**settings),
        path,
        rounds=rounds,
        max_usd=Decimal(max_usd),
        say=said.append,
    )
    return complete, said


# --- asking ------------------------------------------------------------------------------


async def test_the_next_run_asks_only_for_what_is_missing(tmp_path: Path) -> None:
    path = tmp_path / "evals" / "model.jsonl"
    llm = FakeLlm(VALID, httpx.ReadTimeout("too slow"), VALID)

    complete, said = await ask(llm, path, "a", "b", "c")
    assert not complete  # the timeout cost one answer, not the rest of the run
    assert "b: no answer (ReadTimeout: too slow)" in said[1]
    # Two answers for $0.00115 each, and the most that the failed request can have cost.
    assert said[-1] == "this run cost up to $0.010800"
    assert [(a.call, a.round) for a in load_answers(path)] == [("a", 1), ("c", 1)]

    complete, _ = await ask(llm, path, "a", "b", "c")
    assert complete
    assert [(a.call, a.round) for a in load_answers(path)] == [("a", 1), ("c", 1), ("b", 1)]
    assert len(llm.requests) == 4

    await ask(llm, path, "a", "b", "c", rounds=2)
    assert len(load_answers(path)) == 6
    assert len(llm.requests) == 7


async def test_the_answer_is_saved_as_the_model_wrote_it(tmp_path: Path) -> None:
    # With a fact the quote check would drop, and with the attempt that broke the schema.
    data = brandt_insights()
    data["budget"]["quote"] = "our budget is one million euros"
    path = tmp_path / "model.jsonl"

    await ask(FakeLlm("{not json", json.dumps(data)), path, "a")

    [answer] = load_answers(path)
    assert answer.status == "succeeded"
    assert [a.text for a in answer.attempts] == ["{not json", json.dumps(data)]
    assert answer.attempts[1].output_tokens == 1_500
    assert (answer.model, answer.prompt) == ("claude-haiku-5-5", "extract.v2")


async def test_a_run_never_costs_more_than_its_limit(tmp_path: Path) -> None:
    path = tmp_path / "model.jsonl"
    # An answer costs about $0.001, but could cost $0.008: there is room for two.
    complete, said = await ask(FakeLlm(VALID), path, "a", rounds=5, max_usd="0.01")

    assert not complete
    assert said[-1].startswith("stopped at a: up to $0.002")
    answers = load_answers(path)
    assert len(answers) == 2
    assert sum(a.attempts[0].cost_usd for a in answers) < Decimal("0.01")


async def test_a_failed_request_counts_as_the_most_it_can_have_cost(tmp_path: Path) -> None:
    # It may have been paid for, but no answer says how much.
    path = tmp_path / "model.jsonl"
    request = httpx2.Request("POST", "https://claude.test")
    lost = anthropic.APIConnectionError(message="connection lost", request=request)
    llm = FakeLlm(lost, VALID)

    complete, said = await ask(llm, path, "a", "b", max_usd="0.01")  # room for one like that

    assert not complete
    assert "a: no answer (APIConnectionError: connection lost)" in said[0]
    assert said[1].startswith("stopped at b: up to $0.008")
    assert len(llm.requests) == 1


async def test_the_limit_counts_every_request_as_it_is_sent(tmp_path: Path) -> None:
    # A repeated request is longer than the first: it says what was wrong with the answer.
    llm = FakeLlm("{not json", VALID)
    await ask(llm, tmp_path / "model.jsonl", "a")
    first, second = llm.requests
    assert len(second.user) > len(first.user)
    assert second in llm.counted


@pytest.mark.parametrize(
    ("llm", "limit", "attempts"),
    [
        (FakeLlm(VALID, max_input_tokens=3_000), {}, 0),  # 4,000 tokens: too long to ask at all
        # A second attempt could break the budget that every extraction has in production too.
        (FakeLlm("{not json"), {"extraction_budget_usd": Decimal("0.009")}, 1),
    ],
)
async def test_a_call_that_fails_on_its_own_limit_is_a_result(
    llm: FakeLlm, limit: dict[str, Any], attempts: int, tmp_path: Path
) -> None:
    # Only the run's limit ends the run. This one would stop every later run at the same call.
    path = tmp_path / "model.jsonl"
    complete, _ = await ask(llm, path, "a", "b", **limit)

    assert complete
    answers = load_answers(path)
    assert [(a.call, a.status) for a in answers] == [
        ("a", "budget_exceeded"),
        ("b", "budget_exceeded"),
    ]
    assert [len(a.attempts) for a in answers] == [attempts, attempts]


async def test_no_other_model_answers_for_the_one_that_is_measured(tmp_path: Path) -> None:
    llm = FakeLlm(VALID)
    await ask(llm, tmp_path / "model.jsonl", "a")
    assert not llm.requests[0].refusal_fallback


@pytest.mark.parametrize(
    ("settings", "name"),
    [
        ({"llm_provider": "ollama"}, "qwen3-4b_extract.v2.jsonl"),
        ({"llm_provider": "ollama", "extraction_effort": "low"}, "qwen3-4b_extract.v2.jsonl"),
        (
            {"llm_provider": "ollama", "ollama_think": True, "ollama_num_ctx": 32_768},
            "qwen3-4b-ollama_think-True-ollama_num_ctx-32768_extract.v2.jsonl",
        ),
        # With a "/" the answers would be in a folder in which the report doesn't look.
        (
            {"llm_provider": "ollama", "ollama_model": "hf.co/ada/tiny:Q4"},
            "hf.co-ada-tiny-Q4_extract.v2.jsonl",
        ),
        ({}, "claude-haiku-5-5_extract.v2.jsonl"),
        (
            {"extraction_effort": "low", "extraction_max_attempts": 1},
            "claude-haiku-5-5-extraction_effort-low-extraction_max_attempts-1_extract.v2.jsonl",
        ),
    ],
)
def test_what_changes_the_answers_gets_its_own_file(
    settings: dict[str, object], name: str, tmp_path: Path
) -> None:
    assert answers_file(tmp_path, make_settings(**settings)) == tmp_path / name


def test_a_plain_model_name_stands_for_these_settings() -> None:
    """The answers in data/evals/ were given with them. Whoever changes a default has to rename
    those files first. Otherwise old answers would count as answers with the new one."""
    s = make_settings()
    assert (s.ollama_think, s.ollama_num_ctx) == (False, 16_384)
    assert s.ollama_reserved_output_tokens == 4_096
    assert (s.extraction_effort, s.extraction_budget_usd) == ("medium", Decimal("1.00"))
    assert (s.extraction_max_attempts, s.extraction_max_input_tokens) == (3, 150_000)
    assert s.extraction_max_output_tokens == 16_000


def test_no_labelled_call_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # in an installed package, for example: the labels are only in the repository
    monkeypatch.setattr("dealpilot.cli.evals.DATA", tmp_path)
    with pytest.raises(SystemExit, match="no labelled calls in"):
        load_calls(make_settings())


# --- scoring -----------------------------------------------------------------------------

CONTENT = """\
Jonas Weber: What do you need, and by when?
Tobias De Vries: The OEM wants a TISAX label by the end of March.
Jonas Weber: Did you look at anyone else?
Tobias De Vries: AuditFlow, they quoted us eighteen thousand a year.
Matteo Byrne: And a small firm from Bologna helps us with the documents.
Tobias De Vries: We have around thirty thousand euros for the first year.
Jonas Weber: I'll send you the security pack next week."""

NOTHING: dict[str, Any] = {
    "pain_points": [],
    "frameworks": [],
    "compelling_event": None,
    "budget": None,
    "stakeholders": [],
    "meddpicc": dict.fromkeys(
        ("metrics", "economic_buyer", "decision_criteria", "decision_process", "paper_process",
         "identified_pain", "champion")
    ),
    "objections": [],
    "competitors": [],
    "next_steps": [],
    "stage_suggestion": None,
}  # fmt: skip
OEM = "The OEM wants a TISAX label by the end of March"


def cited(value: object, quote: str, confidence: float = 0.9) -> dict[str, object]:
    return {"value": value, "quote": quote, "confidence": confidence}


def insights(**given: object) -> DealInsights:
    return DealInsights.model_validate(NOTHING | given)


def event(deadline: str | None, quote: str = OEM) -> dict[str, object]:
    value = {"description": "OEM asks", "deadline": deadline, "deadline_text": None}
    return cited(value, quote)


def budget(low: int | None, high: int | None, quote: str) -> dict[str, object]:
    return cited({"min_eur": low, "max_eur": high, "notes": None}, quote)


def step(due: str | None, quote: str) -> dict[str, object]:
    value = {"action": "Send it", "owner_name": None, "owner_side": "us", "due_date": due}
    return cited(value, quote)


def person(name: str, quote: str = OEM) -> dict[str, object]:
    return cited({"name": name, "title": None, "side": "prospect", "role": "unknown"}, quote)


def compare(
    labels: DealInsights, answer: DealInsights | None, week_only: tuple[str, ...] = ()
) -> Score:
    call = replace(labelled("a"), labels=labels, week_only=week_only)
    call = replace(call, transcript=replace(call.transcript, content=CONTENT))
    return score(call, answer, min_confidence=0.85)


def values(facts: list[Fact]) -> list[str]:
    return [f.value for f in facts]


def test_the_labels_score_100_percent_against_themselves_and_an_empty_answer_0() -> None:
    calls = load_calls(make_settings())
    assert len(calls) >= 16
    for call in calls:
        labels = label_facts(call)
        same = score(call, call.labels, min_confidence=0.85)
        assert same.found == labels, call.name
        assert same.lost == same.missed == same.extra == same.stopped == []
        assert sum("-W" in v for v in values(labels)) == len(call.week_only), call.name
        for nothing in (insights(), None):
            assert score(call, nothing, min_confidence=0.85).missed == labels


def test_a_date_counts_only_if_it_is_the_right_one() -> None:
    # Seen from the local model: "by the end of March", in a call from November, as a date that
    # was already over. Nobody would have been asked about it.
    s = compare(
        insights(compelling_event=event("2027-03-31")),
        insights(compelling_event=event("2026-03-31")),
    )
    assert values(s.found) == ["OEM asks"]  # the event itself is right
    assert values(s.missed) == ["2027-03-31"]
    assert values(s.extra) == values(s.unasked_extra) == ["2026-03-31"]


@pytest.mark.parametrize(
    ("due", "found"), [("2026-11-23", True), ("2026-11-27", True), ("2026-11-30", False)]
)
def test_any_day_of_the_week_is_right_if_only_the_week_was_said(due: str, found: bool) -> None:
    quote = "I'll send you the security pack next week"
    s = compare(
        insights(next_steps=[step("2026-11-27", quote)]),
        insights(next_steps=[step(due, quote)]),
        week_only=("2026-11-27",),
    )
    assert ("2026-W48" in values(s.found)) is found
    assert (s.unasked_extra == []) is found


def test_the_date_of_a_later_step_is_wrong_in_the_crm() -> None:
    # The CRM has room for one next step, the soonest. If the model misses that one, the date of
    # a later step fills the field: a real date from the call, but not the right one there.
    soon = step("2026-11-20", "And a small firm from Bologna helps us")
    later = step("2026-11-27", "I'll send you the security pack next week")
    labels = insights(next_steps=[soon, later])

    s = compare(labels, insights(next_steps=[later]))
    assert "2026-11-27" in values(s.found)
    assert values(s.unasked) == values(s.unasked_extra) == ["2026-11-27"]

    s = compare(labels, insights(next_steps=[later, soon]))
    assert (values(s.unasked), s.unasked_extra) == (["2026-11-20"], [])


def test_a_budget_is_the_same_amounts_and_not_a_competitors_price() -> None:
    quote = "We have around thirty thousand euros for the first year"
    labels = insights(budget=budget(None, 30_000, quote))
    assert values(compare(labels, insights(budget=budget(30_000, 30_000, quote))).found) == [
        "30000"
    ]
    wrong = compare(
        labels, insights(budget=budget(None, 18_000, "they quoted us eighteen thousand a year"))
    )
    assert (values(wrong.missed), values(wrong.extra)) == (["30000"], ["18000"])
    assert wrong.unasked_extra == []  # a budget is never filled in without asking


def test_names_may_lack_a_title_or_a_first_name() -> None:
    s = compare(
        insights(stakeholders=[person("Dr. Tobias De Vries"), person("Matteo Byrne")]),
        insights(stakeholders=[person("De Vries"), person("Matteo Nieminen")]),
    )
    assert values(s.found) == ["Dr. Tobias De Vries"]
    assert values(s.missed) == ["Matteo Byrne"]
    assert values(s.extra) == ["Matteo Nieminen"]


@pytest.mark.parametrize(
    ("label", "answer", "found"),
    [
        ("Tobias De Vries, up to 30k", "De Vries signs", True),
        # Seen from the local model: the wrong person, with a quote from the right turn.
        ("Tobias De Vries, up to 30k", "Matteo Byrne", False),
        ("Tobias De Vries, if Matteo agrees", "Matteo Byrne", False),
        ("The owners", "Matteo Byrne", False),
        ("The owners", "the family that owns it", True),  # nobody is named: the place decides
    ],
)
def test_who_signs_has_to_be_the_same_person(label: str, answer: str, found: bool) -> None:
    def buyer(who: str, quote: str) -> DealInsights:
        return insights(meddpicc=NOTHING["meddpicc"] | {"economic_buyer": cited(who, quote)})

    people = {"stakeholders": [person("Tobias De Vries"), person("Matteo Byrne")]}
    labels = buyer(label, "We have around thirty thousand euros").model_copy(
        update={"stakeholders": insights(**people).stakeholders}
    )
    s = compare(labels, buyer(answer, "thirty thousand euros for the first year"))
    assert (label in values(s.found)) is found


def test_a_competitor_without_a_name_is_found_by_its_place_in_the_call() -> None:
    bologna = "a small firm from Bologna helps us"
    s = compare(
        insights(competitors=[cited("Unnamed consultancy", bologna)]),
        insights(competitors=[cited("local consultant", "And a small firm from Bologna")]),
    )
    assert values(s.found) == ["Unnamed consultancy"]


def test_a_wrong_competitor_is_wrong_even_with_the_right_quote() -> None:
    quote = "they quoted us eighteen thousand a year"
    s = compare(
        insights(competitors=[cited("AuditFlow", quote)]),
        insights(competitors=[cited("Certivo", quote)]),
    )
    assert values(s.missed) == ["AuditFlow"]
    assert values(s.extra) == values(s.unasked_extra) == ["Certivo"]


def test_free_text_is_found_if_its_quote_comes_from_the_same_turn() -> None:
    labels = insights(pain_points=[cited("No label, no new orders", OEM)])

    def found(quote: str) -> bool:
        return bool(compare(labels, insights(pain_points=[cited("Other words", quote)])).found)

    assert found("wants a TISAX label")
    assert found("Tobias De Vries: The OEM wants a TISAX label")
    assert not found("they quoted us eighteen thousand a year")
    # Three words that are in the text, so the quote check lets them pass. But it is only the
    # name in front of the turn, which proves nothing.
    assert not found("Tobias De Vries")


def test_a_meddpicc_field_is_only_compared_with_the_same_field() -> None:
    def meddpicc(field: str) -> DealInsights:
        return insights(meddpicc=NOTHING["meddpicc"] | {field: cited("TISAX", OEM)})

    assert compare(meddpicc("identified_pain"), meddpicc("identified_pain")).found
    assert not compare(meddpicc("identified_pain"), meddpicc("paper_process")).found


def test_what_the_quote_check_drops_is_lost_if_it_was_true() -> None:
    labels = insights(frameworks=[cited("tisax", OEM)], pain_points=[cited("No label", OEM)])
    answer = insights(
        frameworks=[cited("tisax", "TISAX"), cited("soc2", "SOC 2")],
        pain_points=[
            cited("No label", "The OEM wants the TISAX label by end of March"),  # tidied up
            cited("Too little time", "we will never make it in time"),  # invented
        ],
    )
    s = compare(labels, answer)
    assert s.found == s.missed == []
    assert values(s.lost) == ["tisax", "No label"]
    assert s.lost[0].quote == "TISAX"  # `eval explain` shows why it was dropped
    assert values(s.stopped) == ["soc2", "Too little time"]
    assert sorted(s.reasons) == ["not_found", "not_found", "too_short", "too_short"]


def test_a_fact_said_twice_is_not_lost_if_one_quote_is_good() -> None:
    labels = insights(frameworks=[cited("tisax", OEM)])
    s = compare(labels, insights(frameworks=[cited("tisax", "TISAX"), cited("tisax", OEM)]))
    assert (values(s.found), s.lost, s.reasons) == (["tisax"], [], ["too_short"])


def test_dropped_facts_are_counted_as_in_dealpilot_status() -> None:
    # Two labels, the step and its date, but one quote: `dealpilot status` shows one dropped fact.
    labels = insights(next_steps=[step("2026-11-27", "I'll send you the security pack")])
    s = compare(labels, insights(next_steps=[step("2026-11-27", "security pack")]))
    assert values(s.lost) == ["Send it", "2026-11-27"]
    assert (s.given, s.reasons) == (1, ["too_short"])


def test_a_low_confidence_fact_waits_for_a_person() -> None:
    def wrong(confidence: float) -> list[Fact]:
        rival = cited("Bologna Consulting", "And a small firm from Bologna", confidence)
        return compare(insights(), insights(competitors=[rival])).unasked_extra

    assert values(wrong(0.9)) == ["Bologna Consulting"]
    assert wrong(0.6) == []


# --- the results table ---------------------------------------------------------------------


def saved(call: str, number: int, answer: DealInsights | None) -> SavedAnswer:
    text = answer.model_dump_json() if answer else "{broken"
    attempt = Attempt(
        text=text, stop_reason="end_turn", input_tokens=1, output_tokens=1,
        cost_usd=Decimal("0.002"), latency_ms=90_000,
    )  # fmt: skip
    return SavedAnswer(
        call=call, round=number, model="m", prompt="extract.v2", asked_at=datetime.now(UTC),
        status="succeeded" if answer else "invalid", error=None, attempts=[attempt],
    )  # fmt: skip


def test_the_table_averages_complete_rounds_and_shows_the_spread() -> None:
    a, b = labelled("a"), labelled("b")
    answers = [
        saved("a", 1, a.labels),
        saved("b", 1, b.labels),
        saved("a", 2, a.labels),
        saved("b", 2, None),  # no valid answer: all of its labels are missed
        saved("a", 3, None),  # b is still to come, so round 3 doesn't count yet
    ]
    run = evaluate([a, b], answers, min_confidence=0.85)
    assert run is not None
    text = render([a, replace(b, checked=True)], [run])
    assert "Rounds: 2 with m extract.v2." in text
    assert "A person has checked 1 of 2 calls." in text
    assert "confidence is at least 0.85 (`AUTO_APPLY_MIN_CONFIDENCE`)" in text
    assert "| Frameworks | 2 | 75% (50-100) | 0 (0-0) |" in text
    assert "| Champion | 0 | - | 0 (0-0) |" in text  # nothing to find in these two calls
    assert "| - share of all facts | 0% (0-0) |" in text
    assert "| - without a valid answer in the end | 1 |" in text
    assert "| Time per call (median) | 1 min 30 s |" in text
    assert "| Cost per call (average) | $0.0020 |" in text
    details = explain([a, b], run, "b")
    assert "m extract.v2, round 1\n  found:\n    framework: iso27001" in details
    assert "m extract.v2, round 2\n  missed:" in details

    assert evaluate([a, b], answers[:1], min_confidence=0.85) is None
    assert render([a, b], []) == "No model has answered every call yet."


def test_explain_shows_what_would_fill_the_crm_wrongly() -> None:
    nothing = replace(labelled("a"), labels=insights())
    run = evaluate([nothing], [saved("a", 1, labelled("a").labels)], min_confidence=0.85)
    assert run is not None
    title = "fill the CRM unseen, and differ from the labels"
    assert f"  {title}:\n    framework: iso27001" in explain([nothing], run, "a")


def test_a_round_keeps_its_number_if_an_earlier_one_is_incomplete() -> None:
    a, b = labelled("a"), labelled("b")
    answers = [saved("a", 1, a.labels), saved("a", 2, a.labels), saved("b", 2, b.labels)]
    run = evaluate([a, b], answers, min_confidence=0.85)
    assert run is not None
    assert explain([a, b], run, "a").startswith("m extract.v2, round 2\n")


# --- the saved results ---------------------------------------------------------------------


def test_the_saved_table_is_up_to_date() -> None:
    """So a change to a label, the quote check or the scoring shows in the same commit what it
    does to the numbers."""
    settings = make_settings()
    calls = load_calls(settings)
    table = (ANSWERS / "README.md").read_text(encoding="utf-8")
    fresh = render(calls, load_runs(calls, settings))
    assert table == f"{fresh}\n", "Run: uv run dealpilot eval report --save"


def test_the_free_text_rule_agrees_with_a_careful_reading() -> None:
    """Nobody can see from a percentage whether "same turn" is a good rule. So all free-text
    labels of one round were read next to the answers, without knowing what the rule says."""
    with (ANSWERS / "free_text_reading.csv").open(encoding="utf-8", newline="") as rows:
        read = {(r["call"], r["field"], r["label"]): r["found"] for r in csv.DictReader(rows)}
    calls = load_calls(make_settings())
    answers = load_answers(answers_file(ANSWERS, make_settings(llm_provider="ollama")))
    run = evaluate(calls, answers, min_confidence=0.85)
    assert run is not None
    agrees = []
    for call, scored in zip(calls, run.rounds[1], strict=True):
        for label in label_facts(call):
            field = label.slot.replace("_", " ") or label.kind
            reading = read.get((call.name, field, label.value))  # None: the label was changed
            by_rule = any((f.kind, f.slot, f.value) == (label.kind, label.slot, label.value)
                          for f in scored.found)  # fmt: skip
            if reading in ("yes", "no"):  # the rest is "partly": the rule may say either
                agrees.append(by_rule == (reading == "yes"))
    assert len(agrees) > 100
    assert mean(agrees) > 0.9
