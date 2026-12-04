"""The only module that talks to the Claude API.

`LlmClient` is the seam: the extractor depends on this small protocol, tests use a fake,
and production uses AnthropicLlmClient (official SDK).
"""

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import anthropic
from pydantic import SecretStr

from dealpilot.agents.costs import TokenUsage, cost_usd
from dealpilot.core.config import Settings

# Server-side fallback: if the model declines (stop_reason "refusal"), the API re-runs the
# request on a fallback model it chooses for that refusal category, inside the same call.
# Only some models offer it; Claude Haiku 5.5, for one, does not.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = frozenset(
    {
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
    }
)


@dataclass(frozen=True)
class LlmRequest:
    model: str
    system: str
    user: str
    output_schema: dict[str, Any]
    max_tokens: int
    effort: str
    refusal_fallback: bool = True


@dataclass(frozen=True)
class LlmResponse:
    text: str | None  # the structured-output JSON; None if the model produced no answer
    model: str  # model that produced the final answer (differs after a fallback)
    request_id: str | None
    stop_reason: str | None
    usage: TokenUsage
    cost_usd: Decimal
    latency_ms: int


class LlmClient(Protocol):
    async def count_input_tokens(self, request: LlmRequest) -> int: ...

    async def complete(self, request: LlmRequest) -> LlmResponse: ...


def _usage(u: Any) -> TokenUsage:
    return TokenUsage(
        input_tokens=u.input_tokens or 0,
        output_tokens=u.output_tokens or 0,
        cache_creation_input_tokens=u.cache_creation_input_tokens or 0,
        cache_read_input_tokens=u.cache_read_input_tokens or 0,
    )


def usage_and_cost(message: Any, requested_model: str) -> tuple[TokenUsage, Decimal]:
    """Token totals and cost. After a fallback, `usage.iterations` splits the tokens by the
    model that used them, and each part is priced at its own model's rates."""
    iterations = [
        it for it in (message.usage.iterations or []) if it.type in ("message", "fallback_message")
    ]
    if not iterations:
        usage = _usage(message.usage)
        return usage, cost_usd(message.model or requested_model, usage, strict=False)
    total, cost = TokenUsage(), Decimal(0)
    for it in iterations:
        part = _usage(it)
        total += part
        cost += cost_usd(it.model or requested_model, part, strict=False)
    return total, cost


def final_text(message: Any) -> str | None:
    """Text of the final answer. A fallback block marks where a declined model stopped and
    the fallback model took over; text before it belongs to the declined attempt."""
    texts: list[str] = []
    for block in message.content:
        if block.type == "fallback":
            texts = []
        elif block.type == "text":
            texts.append(block.text)
    return "".join(texts) or None


class AnthropicLlmClient:
    def __init__(
        self, client: anthropic.AsyncAnthropic | None = None, *, api_key: SecretStr | None = None
    ) -> None:
        # api_key=None lets the SDK resolve credentials itself (env var or `ant` profile).
        # The SDK retries 429/5xx/connection errors itself (honouring retry-after).
        self._client = client or anthropic.AsyncAnthropic(
            api_key=api_key.get_secret_value() if api_key else None, timeout=600, max_retries=3
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "AnthropicLlmClient":
        return cls(api_key=settings.anthropic_api_key)

    @staticmethod
    def _system(request: LlmRequest) -> list[dict[str, Any]]:
        # The system prompt is identical for every extraction, so it is cached: later calls
        # within 5 minutes read it at a tenth of the input price.
        return [{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}]

    @staticmethod
    def _format(request: LlmRequest) -> dict[str, Any]:
        return {"type": "json_schema", "schema": request.output_schema}

    async def count_input_tokens(self, request: LlmRequest) -> int:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "system": self._system(request),
            "messages": [{"role": "user", "content": request.user}],
            "output_config": {"format": self._format(request)},
        }
        result = await self._client.messages.count_tokens(**kwargs)
        return result.input_tokens

    async def complete(self, request: LlmRequest) -> LlmResponse:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": self._system(request),
            "messages": [{"role": "user", "content": request.user}],
            # Thinking is always on for this model; effort sets how much it thinks.
            "output_config": {"effort": request.effort, "format": self._format(request)},
        }
        if request.refusal_fallback and request.model in FALLBACK_MODELS:
            kwargs |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}

        started = time.perf_counter()
        # Streaming avoids HTTP timeouts on long thinking + output; we only need the result.
        async with self._client.beta.messages.stream(**kwargs) as stream:
            message = await stream.get_final_message()
            # Anthropic's ID for this request (quote it in support tickets). A message built
            # from a stream doesn't carry it; the stream's HTTP response does.
            request_id = stream.request_id
        latency_ms = int((time.perf_counter() - started) * 1000)

        usage, cost = usage_and_cost(message, request.model)
        return LlmResponse(
            text=final_text(message),
            model=message.model or request.model,
            request_id=request_id,
            stop_reason=message.stop_reason,
            usage=usage,
            cost_usd=cost,
            latency_ms=latency_ms,
        )
