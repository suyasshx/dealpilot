"""Ask a model for structured output until the answer passes our checks, or give up.

Used by the extractor and the follow-up writer. One run:
  1. Count input tokens. Over the limit -> budget_exceeded, nothing spent.
  2. Call the model with a JSON schema, up to max_attempts times. Before each call, stop if
     its worst-case cost could exceed the run budget.
  3. Hand the answer to `parse`. If it raises RejectedAnswer, ask again with the reason added.
Model problems end as a status, not an exception, so every paid call can be recorded. API
errors (network, 5xx after SDK retries, auth) do raise.
"""

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Literal

from pydantic import ValidationError

from dealpilot.agents.llm import LlmClient, LlmRequest, LlmResponse

log = logging.getLogger(__name__)

Status = Literal["succeeded", "invalid", "budget_exceeded", "failed"]
# Retries append the errors to the prompt; allow for that in the cost bound.
_RETRY_INPUT_MARGIN = 1.10


class RejectedAnswer(Exception):
    """The answer breaks a rule. The message goes back to the model."""


@dataclass(frozen=True)
class Limits:
    max_attempts: int
    max_input_tokens: int
    budget_usd: Decimal  # hard cap for the whole run


@dataclass
class Answer[T]:
    status: Status
    value: T | None = None
    calls: list[LlmResponse] = field(default_factory=list)
    error: str | None = None


def describe(exc: ValidationError, limit: int = 15) -> str:
    # include_input=False: never copy transcript content into error text or logs.
    errors = exc.errors(include_input=False, include_url=False)
    lines = [f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in errors]
    more = f" (+{len(lines) - limit} more)" if len(lines) > limit else ""
    return "; ".join(lines[:limit]) + more


async def ask_until_valid[T](
    llm: LlmClient, request: LlmRequest, parse: Callable[[str], T], limits: Limits, *, purpose: str
) -> Answer[T]:
    # Our limit, or the backend's own if smaller (a local model's context window).
    limit = min(limits.max_input_tokens, llm.max_input_tokens or sys.maxsize)
    input_tokens = await llm.count_input_tokens(request)
    if input_tokens > limit:
        return Answer("budget_exceeded", error=f"input is {input_tokens} tokens; limit {limit}")

    question = request.user
    calls: list[LlmResponse] = []
    spent = Decimal(0)
    error = "no attempt made"
    for attempt in range(1, limits.max_attempts + 1):
        worst = llm.worst_case_cost_usd(request, int(input_tokens * _RETRY_INPUT_MARGIN))
        if spent + worst > limits.budget_usd:
            return Answer(
                "budget_exceeded",
                calls=calls,
                error=f"attempt {attempt} could cost up to ${worst}; ${spent} of "
                f"${limits.budget_usd} already spent. Last error: {error}",
            )

        response = await llm.complete(request)
        calls.append(response)
        spent += response.cost_usd
        log.info(
            "llm attempt",
            extra={
                "purpose": purpose,
                "attempt": attempt,
                "model": response.model,
                "stop_reason": response.stop_reason,
                "cost_usd": str(response.cost_usd),
                "latency_ms": response.latency_ms,
            },
        )

        if response.stop_reason == "refusal":
            # Already retried server-side on a fallback model; retrying again won't help.
            return Answer("failed", calls=calls, error="model declined the request")
        if response.stop_reason == "max_tokens":
            error = f"output truncated at max_tokens={request.max_tokens}"
        elif response.text is None:
            error = f"no text in response (stop_reason={response.stop_reason})"
        else:
            try:
                return Answer("succeeded", value=parse(response.text), calls=calls)
            except RejectedAnswer as exc:
                error = str(exc)

        log.warning(
            "llm answer rejected", extra={"purpose": purpose, "attempt": attempt, "error": error}
        )
        # A fresh request (not a reply in a conversation) that carries the errors.
        request = replace(
            request,
            user=f"{question}\n\nYour previous answer was rejected: {error}\n"
            "Return a corrected answer that follows the schema and the rules.",
        )

    return Answer("invalid", calls=calls, error=error)
