"""Test doubles. No test talks to the real Claude API."""

import copy
import json
from decimal import Decimal
from typing import Any

from dealpilot.agents.costs import TokenUsage, cost_usd, worst_case_cost_usd
from dealpilot.agents.llm import LlmRequest, LlmResponse
from tests.conftest import REPO_ROOT

BRANDT_INSIGHTS: dict[str, Any] = json.loads(
    (REPO_ROOT / "tests" / "data" / "brandt_insights.json").read_text(encoding="utf-8")
)


def brandt_insights() -> dict[str, Any]:
    return copy.deepcopy(BRANDT_INSIGHTS)


# A scripted reply: JSON text, a ready LlmResponse, or an exception to raise.
Reply = str | LlmResponse | Exception


def reply(
    text: str | None,
    *,
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5-5",
    usage: TokenUsage = TokenUsage(input_tokens=4_000, output_tokens=1_500),
    free: bool = False,
) -> LlmResponse:
    """A response as the adapter would return it: ~$0.046 at Opus 5.5 prices."""
    return LlmResponse(
        text=text,
        model=model,
        request_id="req_fake",
        stop_reason=stop_reason,
        usage=usage,
        cost_usd=Decimal(0) if free else cost_usd(model, usage),
        latency_ms=7,
    )


class FakeLlm:
    """Returns scripted replies in order (the last one repeats) and records requests."""

    def __init__(
        self,
        *replies: Reply | None,
        input_tokens: int = 4_000,
        max_input_tokens: int | None = None,
        free: bool = False,
    ) -> None:
        self._replies = list(replies) or [json.dumps(BRANDT_INSIGHTS)]
        self.input_tokens = input_tokens
        self.max_input_tokens = max_input_tokens  # like a local model's context window
        self.free = free  # like a local model: no cost, no price table
        self.requests: list[LlmRequest] = []
        self.counted: list[LlmRequest] = []

    def script(self, *replies: Reply) -> None:
        """Replace the scripted replies (the last one repeats)."""
        self._replies = list(replies)

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        # Priced like the Claude adapter, so budget tests use real list prices.
        if self.free:
            return Decimal(0)
        return worst_case_cost_usd(request.model, input_tokens, request.max_tokens)

    async def count_input_tokens(self, request: LlmRequest) -> int:
        self.counted.append(request)
        return self.input_tokens

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        item = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LlmResponse):
            return item
        return reply(item, model=request.model, free=self.free)


class FakeSlack:
    """Records what would be sent to Slack."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.views: list[dict[str, Any]] = []
        self.responses: list[str] = []

    async def post_message(
        self, channel: str, text: str, blocks: list[dict[str, Any]]
    ) -> tuple[str, str]:
        self.posts.append({"channel": channel, "text": text, "blocks": blocks})
        return f"D-{channel}", f"1700000000.{len(self.posts):06d}"

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> None:
        self.updates.append({"channel": channel, "ts": ts, "text": text, "blocks": blocks})

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> None:
        self.views.append(view)

    async def respond(self, response_url: str, text: str) -> None:
        self.responses.append(text)
