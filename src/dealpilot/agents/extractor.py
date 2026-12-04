"""Transcript in, DealInsights out. No database access: the job adapter (agents/job.py)
loads the input and stores the outcome.

One run:
  1. Count input tokens. Over the limit -> budget_exceeded, nothing spent. (No chunking:
     the model's context is far larger than any call we expect; we refuse outliers.)
  2. Call the model with a JSON schema (structured output), up to `max_attempts` times.
     Before each call, stop if its worst-case cost could exceed the run budget.
  3. Validate with Pydantic. On failure, retry with the validation errors appended.
  4. Check every evidence quote against the transcript; drop facts that fail.
The extractor reports model problems as a status instead of raising, so every paid call
ends up recorded. API errors (network, 5xx after SDK retries, auth) do raise.
"""

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal

from anthropic import transform_schema
from pydantic import ValidationError

from dealpilot.agents.costs import TokenUsage, price_for, worst_case_cost_usd
from dealpilot.agents.evidence import DroppedFact, verify_evidence
from dealpilot.agents.llm import LlmClient, LlmRequest, LlmResponse
from dealpilot.agents.prompts import Prompt
from dealpilot.agents.schema import SCHEMA_VERSION, DealInsights
from dealpilot.core.config import Settings

log = logging.getLogger(__name__)

Status = Literal["succeeded", "invalid", "budget_exceeded", "failed"]
OUTPUT_SCHEMA = transform_schema(DealInsights)
# Retries append validation errors to the prompt; allow for that in the cost bound.
_RETRY_INPUT_MARGIN = 1.10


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


def _summarize(exc: ValidationError, limit: int = 15) -> str:
    # include_input=False: never copy transcript content into error text or logs.
    errors = exc.errors(include_input=False, include_url=False)
    lines = [f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in errors]
    more = f" (+{len(lines) - limit} more)" if len(lines) > limit else ""
    return "; ".join(lines[:limit]) + more


class Extractor:
    def __init__(self, llm: LlmClient, settings: Settings, prompt: Prompt) -> None:
        price_for(settings.extraction_model)  # fail fast on a model without a price
        self._llm = llm
        self._s = settings
        self._prompt = prompt

    def _outcome(
        self,
        status: Status,
        *,
        calls: list[LlmResponse] | None = None,
        error: str | None = None,
        insights: DealInsights | None = None,
        dropped: list[DroppedFact] | None = None,
    ) -> ExtractionOutcome:
        return ExtractionOutcome(
            status=status,
            model=self._s.extraction_model,
            prompt_version=self._prompt.version,
            schema_version=SCHEMA_VERSION,
            insights=insights,
            dropped=dropped or [],
            calls=calls or [],
            error=error,
        )

    async def extract(self, doc: TranscriptInput) -> ExtractionOutcome:
        s = self._s
        base = render_user_message(doc)
        request = LlmRequest(
            model=s.extraction_model,
            system=self._prompt.text,
            user=base,
            output_schema=OUTPUT_SCHEMA,
            max_tokens=s.extraction_max_output_tokens,
            effort=s.extraction_effort,
            refusal_fallback=s.extraction_refusal_fallback,
        )

        input_tokens = await self._llm.count_input_tokens(request)
        if input_tokens > s.extraction_max_input_tokens:
            return self._outcome(
                "budget_exceeded",
                error=f"input is {input_tokens} tokens; limit {s.extraction_max_input_tokens}",
            )

        calls: list[LlmResponse] = []
        spent = Decimal(0)
        error = "no attempt made"
        for attempt in range(1, s.extraction_max_attempts + 1):
            worst = worst_case_cost_usd(
                s.extraction_model,
                int(input_tokens * _RETRY_INPUT_MARGIN),
                s.extraction_max_output_tokens,
            )
            if spent + worst > s.extraction_budget_usd:
                return self._outcome(
                    "budget_exceeded",
                    calls=calls,
                    error=f"attempt {attempt} could cost up to ${worst}; ${spent} of "
                    f"${s.extraction_budget_usd} already spent. Last error: {error}",
                )

            response = await self._llm.complete(request)
            calls.append(response)
            spent += response.cost_usd
            log.info(
                "extraction attempt",
                extra={
                    "attempt": attempt,
                    "model": response.model,
                    "stop_reason": response.stop_reason,
                    "cost_usd": str(response.cost_usd),
                    "latency_ms": response.latency_ms,
                },
            )

            if response.stop_reason == "refusal":
                # Already retried server-side on a fallback model; retrying again won't help.
                return self._outcome("failed", calls=calls, error="model declined the request")
            if response.stop_reason == "max_tokens":
                error = f"output truncated at max_tokens={s.extraction_max_output_tokens}"
            elif response.text is None:
                error = f"no text in response (stop_reason={response.stop_reason})"
            else:
                try:
                    insights = DealInsights.model_validate_json(response.text)
                except ValidationError as exc:
                    error = _summarize(exc)
                else:
                    verified, dropped = verify_evidence(insights, doc.content)
                    return self._outcome(
                        "succeeded", insights=verified, dropped=dropped, calls=calls
                    )

            log.warning("extraction attempt invalid", extra={"attempt": attempt, "error": error})
            # A fresh request (not a reply in a conversation) that carries the errors.
            request = replace(
                request,
                user=f"{base}\n\nYour previous answer was rejected: {error}\n"
                "Return a corrected answer that follows the schema and the rules.",
            )

        return self._outcome("invalid", calls=calls, error=error)
