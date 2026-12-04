"""Test doubles. No test talks to the real Claude API."""

import copy
import json
from typing import Any

from dealpilot.agents.costs import TokenUsage, cost_usd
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
) -> LlmResponse:
    """A response as the adapter would return it: ~$0.046 at Opus 5.5 prices."""
    return LlmResponse(
        text=text,
        model=model,
        request_id="req_fake",
        stop_reason=stop_reason,
        usage=usage,
        cost_usd=cost_usd(model, usage),
        latency_ms=7,
    )


class FakeLlm:
    """Returns scripted replies in order (the last one repeats) and records requests."""

    def __init__(self, *replies: Reply | None, input_tokens: int = 4_000) -> None:
        self._replies = list(replies) or [json.dumps(BRANDT_INSIGHTS)]
        self.input_tokens = input_tokens
        self.requests: list[LlmRequest] = []
        self.counted: list[LlmRequest] = []

    def script(self, *replies: Reply) -> None:
        """Replace the scripted replies (the last one repeats)."""
        self._replies = list(replies)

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
        return reply(item, model=request.model)
