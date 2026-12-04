"""The provider-neutral seam between our code and a language model.

The extractor and the generator depend only on `LlmClient`. Implementations:
- agents/claude.py  AnthropicLlmClient: the Claude API (production)
- agents/ollama.py  OllamaLlmClient: a local model via Ollama (free, for development)
- tests/fakes.py    FakeLlm: scripted replies (tests)
agents/clients.py picks one from settings.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from dealpilot.agents.costs import TokenUsage


@dataclass(frozen=True)
class LlmRequest:
    model: str
    system: str
    user: str
    output_schema: dict[str, Any]  # JSON schema the answer must follow
    max_tokens: int
    effort: str  # Claude's thinking effort; ignored by providers without one
    refusal_fallback: bool = True  # Claude's server-side fallback, where the model offers it


@dataclass(frozen=True)
class LlmResponse:
    text: str | None  # the structured-output JSON; None if the model produced no answer
    model: str  # model that produced the final answer (differs after a fallback)
    request_id: str | None
    stop_reason: str | None  # normalized: end_turn | max_tokens | refusal | ...
    usage: TokenUsage
    cost_usd: Decimal
    latency_ms: int


class LlmPermanentError(Exception):
    """The provider rejected the request in a way a retry can't fix: bad request, bad
    credentials, unknown model. Adapters raise this; anything else they let through is
    treated as transient (the job retries with backoff)."""


class LlmClient(Protocol):
    @property
    def max_input_tokens(self) -> int | None:
        """The backend's own input limit when it is smaller than our setting, else None."""
        ...

    async def count_input_tokens(self, request: LlmRequest) -> int: ...

    async def complete(self, request: LlmRequest) -> LlmResponse: ...

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        """Most this request could cost: used to refuse a call that could break a budget."""
        ...
