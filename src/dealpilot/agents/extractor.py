"""Transcript in, DealInsights out. No database access: the job adapter (agents/job.py)
loads the input and stores the outcome.

The asking, with its retries and cost limits, is in agents/ask.py. Here: what to ask, and
checking every evidence quote against the transcript, dropping facts that fail. (No
chunking: the model's context is far larger than any call we expect; we refuse outliers.)
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from anthropic import transform_schema
from pydantic import ValidationError

from dealpilot.agents.ask import Limits, RejectedAnswer, Status, ask_until_valid, describe
from dealpilot.agents.costs import TokenUsage
from dealpilot.agents.evidence import DroppedFact, verify_evidence
from dealpilot.agents.llm import LlmClient, LlmRequest, LlmResponse
from dealpilot.agents.prompts import Prompt
from dealpilot.agents.schema import SCHEMA_VERSION, DealInsights
from dealpilot.core.config import Settings

OUTPUT_SCHEMA = transform_schema(DealInsights)


@dataclass(frozen=True)
class Participant:
    name: str | None
    email: str
    internal: bool


@dataclass(frozen=True)
class TranscriptInput:
    kind: str  # "call" | "email"
    title: str | None
    occurred_at: datetime
    participants: tuple[Participant, ...]
    content: str


@dataclass
class ExtractionOutcome:
    status: Status
    model: str
    prompt_version: str
    schema_version: str
    insights: DealInsights | None = None
    dropped: list[DroppedFact] = field(default_factory=list)
    calls: list[LlmResponse] = field(default_factory=list)
    error: str | None = None

    @property
    def usage(self) -> TokenUsage:
        return sum((c.usage for c in self.calls), TokenUsage())

    @property
    def cost_usd(self) -> Decimal:
        return sum((c.cost_usd for c in self.calls), Decimal(0))

    @property
    def latency_ms(self) -> int:
        return sum(c.latency_ms for c in self.calls)


def render_user_message(doc: TranscriptInput) -> str:
    people = "\n".join(
        f"- {p.name or p.email} <{p.email}> ({'our side' if p.internal else 'prospect'})"
        for p in doc.participants
    )
    # The weekday lets the model resolve "next Thursday" correctly.
    when = doc.occurred_at.strftime("%Y-%m-%d (%A)")
    return (
        f"Conversation date: {when}\n"
        f"Type: {doc.kind}\n"
        f"Title: {doc.title or '-'}\n"
        f"Participants:\n{people}\n\n"
        f"<transcript>\n{doc.content}\n</transcript>"
    )


class Extractor:
    def __init__(self, llm: LlmClient, settings: Settings, prompt: Prompt) -> None:
        self._llm = llm
        self._s = settings
        self._model = settings.llm_model  # Claude or Ollama model, per LLM_PROVIDER
        self._prompt = prompt

    async def extract(self, doc: TranscriptInput) -> ExtractionOutcome:
        s = self._s
        request = LlmRequest(
            model=self._model,
            system=self._prompt.text,
            user=render_user_message(doc),
            output_schema=OUTPUT_SCHEMA,
            max_tokens=s.extraction_max_output_tokens,
            effort=s.extraction_effort,
            refusal_fallback=s.extraction_refusal_fallback,
        )
        limits = Limits(
            max_attempts=s.extraction_max_attempts,
            max_input_tokens=s.extraction_max_input_tokens,
            budget_usd=s.extraction_budget_usd,
        )
        answer = await ask_until_valid(self._llm, request, _parse, limits, purpose="extract")
        insights, dropped = (
            verify_evidence(answer.value, doc.content) if answer.value else (None, [])
        )
        return ExtractionOutcome(
            status=answer.status,
            model=self._model,
            prompt_version=self._prompt.version,
            schema_version=SCHEMA_VERSION,
            insights=insights,
            dropped=dropped,
            calls=answer.calls,
            error=answer.error,
        )


def _parse(text: str) -> DealInsights:
    try:
        return DealInsights.model_validate_json(text)
    except ValidationError as exc:
        raise RejectedAnswer(describe(exc)) from exc
