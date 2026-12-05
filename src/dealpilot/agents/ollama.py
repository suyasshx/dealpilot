"""LlmClient for a local model served by Ollama (https://ollama.com). Free, runs offline.

Used for development and testing; production uses the Claude API (agents/claude.py).
Uses Ollama's /api/chat with `format` set to our JSON schema, which constrains the output to
schema-shaped JSON (same contract as Claude's structured output).

Two things differ from the Claude adapter and are handled here:
- Context window. Ollama runs with a fixed `num_ctx` (prompt + answer) and silently drops
  the start of a prompt that doesn't fit. We report a hard input limit so the extractor
  refuses such a transcript instead of extracting from half of it.
- Token counting. Ollama has no counting endpoint, so we estimate conservatively.
"""

import json
import re
import time
from decimal import Decimal
from typing import Any

import httpx

from dealpilot.agents.costs import TokenUsage
from dealpilot.agents.llm import LlmPermanentError, LlmRequest, LlmResponse

# Real tokenizers average ~4 characters per token for English; 3 overestimates on purpose,
# so a borderline transcript is refused rather than silently truncated.
CHARS_PER_TOKEN_ESTIMATE = 3
_THINK_BLOCK = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)
_STOP_REASONS = {"stop": "end_turn", "length": "max_tokens"}


def _system_with_schema(request: LlmRequest) -> str:
    # Small models follow a schema far better when they can read it, not only be
    # constrained by it.
    return (
        f"{request.system}\n\n## Output format\n\nRespond with one JSON object that matches "
        f"this JSON schema exactly:\n{json.dumps(request.output_schema)}"
    )


class OllamaLlmClient:
    def __init__(
        self,
        *,
        base_url: str,
        num_ctx: int,
        reserved_output_tokens: int,
        timeout_seconds: float,
        think: bool | None = False,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        if reserved_output_tokens >= num_ctx:
            raise ValueError("reserved_output_tokens must be smaller than num_ctx")
        self._num_ctx = num_ctx
        # Reasoning models (e.g. qwen3) "think" before answering by default. Measured on a
        # 4 GB GPU, that alone pushed one extraction past 10 minutes, and the evidence
        # check, not the model's reasoning, is what keeps answers honest here. None: send
        # nothing and let the model decide.
        self._think = think
        self._reserved_output = reserved_output_tokens
        self._http = http or httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)

    @property
    def max_input_tokens(self) -> int:
        return self._num_ctx - self._reserved_output

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        return Decimal(0)  # runs on your own machine

    async def count_input_tokens(self, request: LlmRequest) -> int:
        chars = len(_system_with_schema(request)) + len(request.user)
        return chars // CHARS_PER_TOKEN_ESTIMATE + 1

    async def complete(self, request: LlmRequest) -> LlmResponse:
        body: dict[str, Any] = {
            "model": request.model,
            "stream": False,
            "format": request.output_schema,
            "messages": [
                {"role": "system", "content": _system_with_schema(request)},
                {"role": "user", "content": request.user},
            ],
            "options": {
                "num_ctx": self._num_ctx,
                "num_predict": min(request.max_tokens, self._reserved_output),
            },
        }
        if self._think is not None:
            body["think"] = self._think
        started = time.perf_counter()
        response = await self._http.post("/api/chat", json=body)
        latency_ms = int((time.perf_counter() - started) * 1000)
        if 400 <= response.status_code < 500:
            detail = response.text[:300]
            hint = f" (run: ollama pull {request.model})" if response.status_code == 404 else ""
            raise LlmPermanentError(f"Ollama rejected the request: {detail}{hint}")
        response.raise_for_status()  # 5xx: transient, the job retries

        data = response.json()
        content = data.get("message", {}).get("content") or ""
        # Some reasoning models put their thinking inline before the answer.
        text = _THINK_BLOCK.sub("", content).strip() or None
        return LlmResponse(
            text=text,
            model=data.get("model", request.model),
            request_id=None,
            stop_reason=_STOP_REASONS.get(data.get("done_reason", ""), data.get("done_reason")),
            usage=TokenUsage(
                input_tokens=data.get("prompt_eval_count", 0),
                output_tokens=data.get("eval_count", 0),
            ),
            cost_usd=Decimal(0),
            latency_ms=latency_ms,
        )
