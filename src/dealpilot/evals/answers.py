"""Ask a model about every labelled call and keep its raw answers.

One JSON line per answer, in one file per model and prompt version. The text is kept as the
model wrote it, before the quote check, so the scoring (and the check itself) can change
without asking the model again. A local model needs minutes per call, so a run can be stopped
at any time: the next one asks only for what is missing.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
import httpx
from pydantic import BaseModel

from dealpilot.agents.ask import Status
from dealpilot.agents.extractor import ExtractionOutcome, Extractor, TranscriptInput
from dealpilot.agents.llm import LlmClient
from dealpilot.agents.prompts import load_prompt
from dealpilot.agents.schema import DealInsights
from dealpilot.core.config import Settings


@dataclass(frozen=True)
class LabelledCall:
    name: str
    transcript: TranscriptInput
    labels: DealInsights
    checked: bool  # has a person checked the labels?
    week_only: tuple[str, ...] = ()  # labelled dates for which only the week was said


class Attempt(BaseModel):
    """One request. An answer can take several, when the first ones break the schema."""

    text: str | None
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int


class SavedAnswer(BaseModel):
    call: str
    round: int
    model: str
    prompt: str
    asked_at: datetime
    status: Status
    error: str | None
    attempts: list[Attempt]


def answers_file(directory: Path, settings: Settings) -> Path:
    model = settings.llm_model.replace(":", "-")  # Windows allows no ":" in a file name
    return directory / f"{model}_{settings.extraction_prompt_version}.jsonl"


def load_answers(path: Path) -> list[SavedAnswer]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as lines:
        return [SavedAnswer.model_validate_json(line) for line in lines]


async def ask_missing(
    calls: Sequence[LabelledCall],
    llm: LlmClient,
    settings: Settings,
    path: Path,
    *,
    rounds: int,
    max_usd: Decimal,
    say: Callable[[str], None],
) -> bool:
    """Ask for every answer that isn't in the file yet, one after the other, and save each one
    at once. False if some are still missing at the end."""
    prompt = load_prompt(settings.extraction_prompt_version)
    have = {(a.call, a.round) for a in load_answers(path)}
    spent = Decimal(0)
    complete = True
    for number in range(1, rounds + 1):
        for call in calls:
            if (call.name, number) in have:
                continue
            # What is left of the limit is this extraction's budget: the extractor sends no
            # request that could cost more than that.
            budget = min(settings.extraction_budget_usd, max_usd - spent)
            limited = settings.model_copy(update={"extraction_budget_usd": budget})
            try:
                outcome = await Extractor(llm, limited, prompt).extract(call.transcript)
            except (httpx.HTTPError, anthropic.APIError) as exc:
                say(f"round {number}  {call.name}: no answer ({type(exc).__name__}: {exc})")
                if settings.llm_provider == "anthropic":
                    return False  # it may have cost money that nobody counted, so stop
                complete = False  # one timeout must not end a free run that takes all night
                continue
            spent += outcome.cost_usd
            if outcome.status == "budget_exceeded":
                say(f"stopped at {call.name}, after ${spent}: {outcome.error}")
                return False
            _append(path, _to_save(call.name, number, outcome))
            seconds = outcome.latency_ms // 1000
            say(
                f"round {number}  {call.name:28} {outcome.status}  "
                f"{seconds // 60}m {seconds % 60:02}s  ${outcome.cost_usd}"
            )
    return complete


def _to_save(call: str, number: int, outcome: ExtractionOutcome) -> SavedAnswer:
    return SavedAnswer(
        call=call,
        round=number,
        model=outcome.model,
        prompt=outcome.prompt_version,
        asked_at=datetime.now(UTC),
        status=outcome.status,
        error=outcome.error,
        attempts=[
            Attempt(
                text=c.text,
                stop_reason=c.stop_reason,
                input_tokens=c.usage.prompt_tokens,
                output_tokens=c.usage.output_tokens,
                cost_usd=c.cost_usd,
                latency_ms=c.latency_ms,
            )
            for c in outcome.calls
        ],
    )


def _append(path: Path, answer: SavedAnswer) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as lines:
        lines.write(answer.model_dump_json() + "\n")
