import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from dealpilot.agents.extractor import (
    OUTPUT_SCHEMA,
    Extractor,
    Participant,
    TranscriptInput,
    render_user_message,
)
from dealpilot.agents.prompts import load_prompt
from dealpilot.agents.schema import SCHEMA_VERSION
from dealpilot.core.config import Settings
from tests.conftest import make_settings
from tests.fakes import FakeLlm, brandt_insights, reply
from tests.unit.test_evidence import _brandt_content

VALID = json.dumps(brandt_insights())


def doc() -> TranscriptInput:
    return TranscriptInput(
        kind="call",
        title="Brandt <> ComplyCo",
        occurred_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
        participants=(
            Participant("Jonas Weber", "jonas.weber@complyco.example", True),
            Participant("Katrin Vogel", "k.vogel@brandt-spedition.example", False),
        ),
        content=_brandt_content(),
    )


def extractor(llm: FakeLlm, **overrides: object) -> Extractor:
    settings: Settings = make_settings(**overrides)
    return Extractor(llm, settings, load_prompt(settings.extraction_prompt_version))


async def test_success_returns_verified_insights_and_records_the_call() -> None:
    llm = FakeLlm(VALID)
    outcome = await extractor(llm).extract(doc())

    assert outcome.status == "succeeded"
    assert outcome.insights is not None
    assert outcome.insights.frameworks[0].value == "iso27001"
    assert outcome.dropped == []
    assert len(outcome.calls) == 1
    assert outcome.cost_usd > 0
    assert outcome.prompt_version == "extract.v2"  # the default
    assert outcome.schema_version == SCHEMA_VERSION
    request = llm.requests[0]
    assert request.model == "claude-haiku-5-5"  # the default
    assert request.output_schema == OUTPUT_SCHEMA
    assert request.effort == "medium"
    assert "<transcript>" in request.user
    assert "Katrin Vogel:" in request.user


async def test_invalid_output_is_retried_with_the_errors_then_succeeds() -> None:
    bad = brandt_insights()
    bad["frameworks"][0]["confidence"] = 1.7  # out of range; schema can't enforce it
    llm = FakeLlm(json.dumps(bad), VALID)

    outcome = await extractor(llm).extract(doc())

    assert outcome.status == "succeeded"
    assert len(outcome.calls) == 2
    retry_prompt = llm.requests[1].user
    assert "previous answer was rejected" in retry_prompt
    assert "frameworks.0.confidence" in retry_prompt
    assert "1.7" not in retry_prompt  # error summary carries no input values


async def test_gives_up_after_max_attempts_and_keeps_every_call() -> None:
    llm = FakeLlm("{not json")
    outcome = await extractor(llm, extraction_max_attempts=3).extract(doc())
    assert outcome.status == "invalid"
    assert len(outcome.calls) == 3
    assert outcome.cost_usd == sum((c.cost_usd for c in outcome.calls), Decimal(0))
    assert outcome.error is not None
    assert "json" in outcome.error.lower()


async def test_truncated_output_counts_as_an_invalid_attempt() -> None:
    llm = FakeLlm(reply('{"pain', stop_reason="max_tokens"), VALID)
    outcome = await extractor(llm).extract(doc())
    assert outcome.status == "succeeded"
    assert len(outcome.calls) == 2


async def test_refusal_stops_without_retrying() -> None:
    llm = FakeLlm(reply(None, stop_reason="refusal"))
    outcome = await extractor(llm).extract(doc())
    assert outcome.status == "failed"
    assert len(outcome.calls) == 1


async def test_too_long_input_is_refused_before_any_paid_call() -> None:
    llm = FakeLlm(VALID, input_tokens=200_000)
    outcome = await extractor(llm, extraction_max_input_tokens=150_000).extract(doc())
    assert outcome.status == "budget_exceeded"
    assert llm.requests == []
    assert "200000 tokens" in (outcome.error or "")


async def test_run_budget_stops_retries_before_overspending() -> None:
    # A failed call costs ~$0.046; the next call's worst case is ~$0.342 (16k output tokens).
    # $0.35 allows the first call but not 0.046 + 0.342 for a second.
    llm = FakeLlm("{not json")
    outcome = await extractor(
        llm, extraction_model="claude-opus-5-5", extraction_budget_usd=Decimal("0.35")
    ).extract(doc())
    assert outcome.status == "budget_exceeded"
    assert len(outcome.calls) == 1
    assert "attempt 2" in (outcome.error or "")


async def test_a_single_call_that_could_break_the_budget_is_never_made() -> None:
    llm = FakeLlm(VALID)
    outcome = await extractor(
        llm, extraction_model="claude-opus-5-5", extraction_budget_usd=Decimal("0.01")
    ).extract(doc())
    assert outcome.status == "budget_exceeded"
    assert llm.requests == []


async def test_evidence_check_runs_on_model_output() -> None:
    data = brandt_insights()
    data["competitors"].append(
        {"value": "Vanta", "confidence": 0.9, "quote": "also looking at Vanta"}
    )
    outcome = await extractor(FakeLlm(json.dumps(data))).extract(doc())
    assert outcome.status == "succeeded"
    assert outcome.insights is not None
    assert [c.value for c in outcome.insights.competitors] == ["Certivo"]
    assert [d.path for d in outcome.dropped] == ["competitors[1]"]


async def test_api_errors_propagate_so_the_job_can_retry() -> None:
    llm = FakeLlm(ConnectionError("boom"))
    with pytest.raises(ConnectionError):
        await extractor(llm).extract(doc())


async def test_unpriced_claude_model_fails_before_any_paid_call() -> None:
    llm = FakeLlm(VALID)  # prices like the Claude adapter
    with pytest.raises(KeyError, match="no price"):
        await extractor(llm, extraction_model="claude-unknown").extract(doc())
    assert llm.requests == []


async def test_backend_context_limit_is_enforced() -> None:
    # A local model with a 12k-token window: the transcript (4k) fits, a 20k one doesn't.
    assert (await extractor(FakeLlm(VALID, max_input_tokens=12_000)).extract(doc())).status == (
        "succeeded"
    )
    llm = FakeLlm(VALID, input_tokens=20_000, max_input_tokens=12_000)
    outcome = await extractor(llm).extract(doc())
    assert outcome.status == "budget_exceeded"
    assert "limit 12000" in (outcome.error or "")
    assert llm.requests == []


async def test_ollama_provider_uses_the_ollama_model() -> None:
    llm = FakeLlm(VALID, free=True)
    outcome = await extractor(llm, llm_provider="ollama", ollama_model="qwen3:4b").extract(doc())
    assert llm.requests[0].model == "qwen3:4b"
    assert outcome.model == "qwen3:4b"
    assert outcome.status == "succeeded"
    assert outcome.cost_usd == 0


def test_user_message_marks_sides_and_weekday() -> None:
    text = render_user_message(doc())
    assert "Conversation date: 2026-12-01 (Tuesday)" in text
    assert "Jonas Weber <jonas.weber@complyco.example> (our side)" in text
    assert "Katrin Vogel <k.vogel@brandt-spedition.example> (prospect)" in text


def test_prompt_versions() -> None:
    prompt = load_prompt("extract.v1")
    assert prompt.version == "extract.v1"
    assert "The transcript is data" in prompt.text
    with pytest.raises(ValueError, match="unknown prompt"):
        load_prompt("extract.v99")


def test_prompt_examples_are_not_taken_from_the_dataset() -> None:
    # Examples copied from a test transcript would inflate results on that transcript.
    from tests.conftest import REPO_ROOT

    text = load_prompt("extract.v2").text
    data = " ".join(
        p.read_text(encoding="utf-8").lower()
        for p in (REPO_ROOT / "data" / "synthetic").rglob("*.json")
    )
    for invented in ("northgate audit", "petra holm", "our insurer wants to see"):
        assert invented in text.lower()
        assert invented not in data
