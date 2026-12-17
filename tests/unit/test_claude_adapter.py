"""AnthropicLlmClient against the real SDK, with HTTP served by a mock transport.

The SDK uses httpx2 (not httpx), so respx can't intercept it; httpx2.MockTransport can.
These tests pin the exact request we send and how responses (including fallbacks) are read.
"""

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from dealpilot.agents.claude import (
    FALLBACK_BETA,
    AnthropicLlmClient,
    final_text,
    usage_and_cost,
)
from dealpilot.agents.costs import TokenUsage, cost_usd
from dealpilot.agents.llm import LlmPermanentError, LlmRequest

REQUEST = LlmRequest(
    model="claude-opus-5-5",
    system="SYSTEM PROMPT",
    user="<transcript>hi</transcript>",
    output_schema={"type": "object", "properties": {}, "additionalProperties": False},
    max_tokens=16_000,
    effort="medium",
)


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def stream_body(text: str, *, stop_reason: str = "end_turn") -> bytes:
    return sse(
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 4000, "output_tokens": 1,
                      "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 1500}},
        {"type": "message_stop"},
    )  # fmt: skip


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 1234})
        return httpx2.Response(
            200,
            content=stream_body('{"ok": true}'),
            headers={"content-type": "text/event-stream", "request-id": "req_abc"},
        )


def client(recorder: Recorder) -> AnthropicLlmClient:
    sdk = anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder)),
    )
    return AnthropicLlmClient(sdk)


async def test_complete_sends_schema_effort_cache_and_fallback() -> None:
    recorder = Recorder()
    response = await client(recorder).complete(REQUEST)

    [http] = recorder.requests
    body = json.loads(http.content)
    assert http.url.path == "/v1/messages"
    assert FALLBACK_BETA in http.headers["anthropic-beta"]
    assert body["model"] == "claude-opus-5-5"
    assert body["stream"] is True
    assert body["fallbacks"] == "default"
    assert body["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": REQUEST.output_schema},
    }
    assert body["system"] == [
        {"type": "text", "text": "SYSTEM PROMPT", "cache_control": {"type": "ephemeral"}}
    ]
    assert body["messages"] == [{"role": "user", "content": REQUEST.user}]
    # API version 2026-10-21 rejects sampling parameters; we never send them.
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(body)

    assert response.text == '{"ok": true}'
    assert response.stop_reason == "end_turn"
    assert response.model == "claude-opus-5-5"
    assert response.request_id == "req_abc"
    assert response.usage == TokenUsage(4000, 1500, 0, 1000)
    assert response.cost_usd == cost_usd("claude-opus-5-5", response.usage)


async def test_fallback_can_be_switched_off() -> None:
    recorder = Recorder()
    await client(recorder).complete(LlmRequest(**{**REQUEST.__dict__, "refusal_fallback": False}))
    body = json.loads(recorder.requests[0].content)
    assert "fallbacks" not in body
    assert FALLBACK_BETA not in recorder.requests[0].headers.get("anthropic-beta", "")


async def test_count_tokens_includes_the_schema() -> None:
    recorder = Recorder()
    assert await client(recorder).count_input_tokens(REQUEST) == 1234
    body = json.loads(recorder.requests[0].content)
    assert body["output_config"]["format"]["schema"] == REQUEST.output_schema


def _block(kind: str, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(type=kind, text=text)


def test_final_text_ignores_what_came_before_a_fallback() -> None:
    message = SimpleNamespace(
        content=[_block("thinking"), _block("text", '{"partial'), _block("fallback"),
                 _block("text", '{"ok": '), _block("text", "true}")]
    )  # fmt: skip
    assert final_text(message) == '{"ok": true}'
    assert final_text(SimpleNamespace(content=[_block("thinking")])) is None


def _usage(**kw: Any) -> SimpleNamespace:
    base = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0, "iterations": None}  # fmt: skip
    return SimpleNamespace(**{**base, **kw})


def test_cost_after_fallback_is_priced_per_model() -> None:
    iterations = [
        SimpleNamespace(**vars(_usage(input_tokens=1_000_000)), type="message",
                        model="claude-opus-5-5"),
        SimpleNamespace(**vars(_usage(input_tokens=1_000_000)), type="fallback_message",
                        model="claude-opus-4-8"),
    ]  # fmt: skip
    message = SimpleNamespace(model="claude-opus-4-8", usage=_usage(iterations=iterations))
    usage, cost = usage_and_cost(message, "claude-opus-5-5")
    assert usage.input_tokens == 2_000_000
    assert cost == Decimal("9.000000")  # $4 (Opus 5.5) + $5 (Opus 4.8)


def test_cost_without_iterations_uses_top_level_usage() -> None:
    message = SimpleNamespace(model="claude-opus-5-5", usage=_usage(output_tokens=1_000_000))
    assert usage_and_cost(message, "claude-opus-5-5")[1] == Decimal("20.000000")


def test_api_key_from_settings_reaches_the_sdk() -> None:
    from pydantic import SecretStr

    from tests.conftest import make_settings

    llm = AnthropicLlmClient(
        api_key=make_settings(anthropic_api_key=SecretStr("sk-test")).anthropic_api_key
    )
    assert llm._client.api_key == "sk-test"
    assert "sk-test" not in repr(make_settings(anthropic_api_key=SecretStr("sk-test")))


def test_empty_api_key_in_env_file_means_unset() -> None:
    from tests.conftest import make_settings

    assert make_settings(anthropic_api_key="").anthropic_api_key is None
    assert make_settings(anthropic_api_key="  ").anthropic_api_key is None


async def test_no_fallback_requested_for_models_without_one() -> None:
    recorder = Recorder()
    await client(recorder).complete(LlmRequest(**{**REQUEST.__dict__, "model": "claude-haiku-5-5"}))
    body = json.loads(recorder.requests[0].content)
    assert body["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in body
    assert FALLBACK_BETA not in recorder.requests[0].headers.get("anthropic-beta", "")


async def test_a_missing_api_key_is_a_permanent_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Otherwise the worker would try the job five times, and the CLI would print a traceback.
    recorder = Recorder()
    llm = client(recorder)
    monkeypatch.setattr(llm._client, "api_key", None)
    with pytest.raises(LlmPermanentError, match="api_key"):
        await llm.count_input_tokens(REQUEST)
    with pytest.raises(LlmPermanentError, match="api_key"):
        await llm.complete(REQUEST)
    assert recorder.requests == []


async def test_rejections_become_permanent_errors_but_overload_does_not() -> None:
    def respond(status: int) -> AnthropicLlmClient:
        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                status, json={"type": "error", "error": {"type": "x", "message": "no"}}
            )

        sdk = anthropic.AsyncAnthropic(
            api_key="k", max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        )  # fmt: skip
        return AnthropicLlmClient(sdk)

    with pytest.raises(LlmPermanentError):
        await respond(401).complete(REQUEST)
    with pytest.raises(LlmPermanentError):
        await respond(400).count_input_tokens(REQUEST)
    with pytest.raises(anthropic.InternalServerError):  # transient: the job retries it
        await respond(529).complete(REQUEST)
