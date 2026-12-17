"""Ask a model about every labelled call and keep its raw answers.

One JSON line per answer, in one file per model (with its settings) and prompt version. The
text is kept as the model wrote it, before the quote check, so the scoring (and the check itself)
can change without asking the model again. A local model needs minutes per call, so a run can be
stopped at any time: the next one asks only for what is missing.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx
from pydantic import BaseModel

from dealpilot.agents.ask import Status
from dealpilot.agents.extractor import ExtractionOutcome, Extractor, TranscriptInput
from dealpilot.agents.llm import LlmClient, LlmRequest, LlmResponse
from dealpilot.agents.prompts import load_prompt
from dealpilot.agents.schema import DealInsights
from dealpilot.core.config import Settings

# In a label file's "annotator", after the name of who wrote the labels.
UNCHECKED = "(not human-reviewed)"
CHECKED = "(checked by "  # ... a person, on a date. Only `gold.py review` writes this.


def is_checked(label_file: dict[str, Any]) -> bool:
    return CHECKED in (label_file.get("annotator") or "")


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
    model: str  # see model_name()
    prompt: str
    asked_at: datetime
    status: Status
    error: str | None
    attempts: list[Attempt]


# The settings that can change an answer, or decide whether there is one.
ASKED_WITH = {
    "ollama": ("ollama_think", "ollama_num_ctx", "ollama_reserved_output_tokens"),
    "anthropic": ("extraction_effort", "extraction_budget_usd"),
}
LIMITS = ("extraction_max_attempts", "extraction_max_input_tokens", "extraction_max_output_tokens")


def model_name(settings: Settings) -> str:
    """The model, and each of its settings that isn't our default. With another setting it is
    measured apart: in its own file, and in its own column of the table."""
    name = settings.llm_model
    for setting in (*ASKED_WITH[settings.llm_provider], *LIMITS):
        value = getattr(settings, setting)
        if value != Settings.model_fields[setting].default:
            name += f" {setting}={value}"
    return name


def answers_file(directory: Path, settings: Settings) -> Path:
    name = f"{model_name(settings)}_{settings.extraction_prompt_version}"
    # A model's name can have a ":" (not allowed on Windows) or a "/" (a folder).
    return directory / f"{re.sub(r'[^\w.]+', '-', name)}.jsonl"


def load_answers(path: Path) -> list[SavedAnswer]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as lines:
        return [SavedAnswer.model_validate_json(line) for line in lines]


class LimitReached(Exception):
    """The next request could cost more than what is left of the limit."""


class Capped:
    """A model that never costs more than max_usd. Before each request it sets aside the most
    that one can cost, and the answer then says what it did cost. A request that fails may have
    been paid for all the same, so for that one the whole sum stays set aside."""

    def __init__(self, llm: LlmClient, max_usd: Decimal) -> None:
        self._llm = llm
        self._max_usd = max_usd
        self.spent = Decimal(0)

    @property
    def max_input_tokens(self) -> int | None:
        return self._llm.max_input_tokens

    async def count_input_tokens(self, request: LlmRequest) -> int:
        return await self._llm.count_input_tokens(request)

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        return self._llm.worst_case_cost_usd(request, input_tokens)

    async def complete(self, request: LlmRequest) -> LlmResponse:
        tokens = await self._llm.count_input_tokens(request)  # counting is free
        worst = self._llm.worst_case_cost_usd(request, tokens)
        if self.spent + worst > self._max_usd:
            raise LimitReached(f"the next request could cost up to ${worst}")
        self.spent += worst
        response = await self._llm.complete(request)
        self.spent += response.cost_usd - worst
        return response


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
    at once. False if some are still missing at the end.

    Giving up on a call is an answer too: what is too long for the model stays too long."""
    # If this model declines, no other one may answer for it: this one is measured, and the
    # limit only knows its price.
    alone = settings.model_copy(update={"extraction_refusal_fallback": False})
    capped = Capped(llm, max_usd)
    extractor = Extractor(capped, alone, load_prompt(settings.extraction_prompt_version))
    have = {(a.call, a.round) for a in load_answers(path)}
    complete = True
    for number in range(1, rounds + 1):
        for call in calls:
            if (call.name, number) in have:
                continue
            try:
                outcome = await extractor.extract(call.transcript)
            except LimitReached as exc:
                say(f"stopped at {call.name}: up to ${capped.spent} spent, and {exc}")
                return False
            except (httpx.HTTPError, anthropic.APIError) as exc:
                # One timeout must not end a run that takes all night.
                say(f"round {number}  {call.name}: no answer ({type(exc).__name__}: {exc})")
                complete = False
                continue
            _append(path, _to_save(call.name, number, model_name(settings), outcome))
            seconds = outcome.latency_ms // 1000
            why = f"  {outcome.error}" if outcome.error else ""
            say(
                f"round {number}  {call.name:28} {outcome.status}  "
                f"{seconds // 60}m {seconds % 60:02}s  ${outcome.cost_usd}{why}"
            )
    if capped.spent:  # with the attempts that were lost when a request failed
        say(f"this run cost up to ${capped.spent}")
    return complete


def _to_save(call: str, number: int, model: str, outcome: ExtractionOutcome) -> SavedAnswer:
    return SavedAnswer(
        call=call,
        round=number,
        model=model,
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
