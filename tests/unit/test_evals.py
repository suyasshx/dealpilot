"""The eval, with a fake model: asking and saving."""

import json
from decimal import Decimal
from pathlib import Path

import httpx

from dealpilot.agents.schema import DealInsights
from dealpilot.evals.answers import LabelledCall, answers_file, ask_missing, load_answers
from tests.conftest import make_settings
from tests.fakes import FakeLlm, brandt_insights
from tests.unit.test_extractor import doc

VALID = json.dumps(brandt_insights())


def labelled(name: str) -> LabelledCall:
    return LabelledCall(name, doc(), DealInsights.model_validate(brandt_insights()), checked=False)


async def ask(
    llm: FakeLlm, path: Path, *names: str, rounds: int = 1, max_usd: str = "1"
) -> tuple[bool, list[str]]:
    said: list[str] = []
    complete = await ask_missing(
        [labelled(n) for n in names],
        llm,
        make_settings(),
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
    assert said[-1].startswith("stopped at a, after $0.002")
    answers = load_answers(path)
    assert len(answers) == 2
    assert sum(a.attempts[0].cost_usd for a in answers) < Decimal("0.01")


def test_one_file_per_model_and_prompt(tmp_path: Path) -> None:
    local = make_settings(llm_provider="ollama")
    assert answers_file(tmp_path, local).name == "qwen3-4b_extract.v2.jsonl"
    assert answers_file(tmp_path, make_settings()).name == "claude-haiku-5-5_extract.v2.jsonl"
