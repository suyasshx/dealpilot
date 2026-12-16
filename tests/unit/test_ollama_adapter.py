"""OllamaLlmClient with HTTP mocked by respx (it uses httpx)."""

import json
from decimal import Decimal

import httpx
import pytest
import respx

from dealpilot.agents.claude import AnthropicLlmClient
from dealpilot.agents.clients import build_llm_client
from dealpilot.agents.costs import TokenUsage
from dealpilot.agents.llm import LlmPermanentError, LlmRequest
from dealpilot.agents.ollama import OllamaLlmClient
from tests.conftest import make_settings

BASE = "http://ollama.test"
REQUEST = LlmRequest(
    model="qwen3:4b",
    system="SYSTEM",
    user="<transcript>hello</transcript>",
    output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    max_tokens=16_000,
    effort="medium",
)


def client() -> OllamaLlmClient:
    return OllamaLlmClient(
        base_url=BASE, num_ctx=16_384, reserved_output_tokens=4_096, timeout_seconds=5
    )


def chat_reply(content: str, *, done_reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "qwen3:4b",
            "message": {"role": "assistant", "content": content},
            "done": True,
            "done_reason": done_reason,
            "prompt_eval_count": 812,
            "eval_count": 95,
        },
    )


@respx.mock
async def test_request_constrains_output_to_the_schema_and_fits_the_window() -> None:
    route = respx.post(f"{BASE}/api/chat").mock(return_value=chat_reply('{"ok": true}'))
    response = await client().complete(REQUEST)

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "qwen3:4b"
    assert body["stream"] is False
    assert body["format"] == REQUEST.output_schema
    assert body["options"] == {"num_ctx": 16_384, "num_predict": 4_096}  # capped to reserve
    assert body["think"] is False  # reasoning mode off by default
    system, user = body["messages"]
    assert system["role"] == "system"
    assert system["content"].startswith("SYSTEM")
    assert json.dumps(REQUEST.output_schema) in system["content"]  # schema shown to the model
    assert user == {"role": "user", "content": REQUEST.user}

    assert response.text == '{"ok": true}'
    assert response.stop_reason == "end_turn"
    assert response.usage == TokenUsage(input_tokens=812, output_tokens=95)
    assert response.cost_usd == Decimal(0)


@respx.mock
async def test_truncation_is_reported_like_claude() -> None:
    respx.post(f"{BASE}/api/chat").mock(return_value=chat_reply('{"ok": tr', done_reason="length"))
    assert (await client().complete(REQUEST)).stop_reason == "max_tokens"


@respx.mock
async def test_inline_thinking_is_removed() -> None:
    respx.post(f"{BASE}/api/chat").mock(
        return_value=chat_reply('<think>\nhmm, let me see\n</think>\n{"ok": true}')
    )
    assert (await client().complete(REQUEST)).text == '{"ok": true}'


@respx.mock
async def test_missing_model_is_permanent_with_a_hint() -> None:
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(404, json={"error": "model 'qwen3:4b' not found"})
    )
    with pytest.raises(LlmPermanentError, match="ollama pull qwen3:4b"):
        await client().complete(REQUEST)


@respx.mock
async def test_server_errors_and_a_stopped_ollama_are_transient() -> None:
    respx.post(f"{BASE}/api/chat").mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await client().complete(REQUEST)

    respx.post(f"{BASE}/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(httpx.ConnectError):  # not LlmPermanentError: the job will retry
        await client().complete(REQUEST)


async def test_token_estimate_is_conservative_and_window_limit_reported() -> None:
    llm = client()
    estimate = await llm.count_input_tokens(REQUEST)
    real_chars = len(REQUEST.user) + len(REQUEST.system) + len(json.dumps(REQUEST.output_schema))
    assert estimate > real_chars / 4  # more than the typical 4 chars/token
    assert llm.max_input_tokens == 16_384 - 4_096
    assert llm.worst_case_cost_usd(REQUEST, 10_000) == Decimal(0)


def test_reserve_must_leave_room_for_input() -> None:
    with pytest.raises(ValueError, match="smaller than num_ctx"):
        OllamaLlmClient(base_url=BASE, num_ctx=4_096, reserved_output_tokens=4_096,
                        timeout_seconds=5)  # fmt: skip


def test_factory_picks_the_provider() -> None:
    assert isinstance(build_llm_client(make_settings(llm_provider="ollama")), OllamaLlmClient)
    claude = build_llm_client(make_settings(llm_provider="anthropic"), sdk_retries=0)
    assert isinstance(claude, AnthropicLlmClient)
    assert claude._client.max_retries == 0
    assert make_settings(llm_provider="ollama", ollama_model="qwen3:4b").llm_model == "qwen3:4b"
    assert make_settings(llm_provider="anthropic").llm_model == "claude-haiku-5-5"


@respx.mock
async def test_think_can_be_left_to_the_model() -> None:
    route = respx.post(f"{BASE}/api/chat").mock(return_value=chat_reply('{"ok": true}'))
    llm = OllamaLlmClient(
        base_url=BASE, num_ctx=16_384, reserved_output_tokens=4_096, timeout_seconds=5, think=None
    )
    await llm.complete(REQUEST)
    assert "think" not in json.loads(route.calls.last.request.content)
