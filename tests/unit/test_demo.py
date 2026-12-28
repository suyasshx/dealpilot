"""The demo stays apart from the real thing."""

import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts

from dealpilot.agents.llm import LlmPermanentError, LlmRequest
from dealpilot.api.app import create_app
from dealpilot.demo.app import create_demo_app
from dealpilot.demo.build import demo_settings, said_in, sample_calls
from dealpilot.demo.stand_ins import SavedAnswers
from tests.conftest import make_settings

URL = "postgresql+asyncpg://unused/demo"


def test_only_the_demo_has_a_door_without_a_login() -> None:
    def paths(app: FastAPI) -> set[str | None]:
        return {route.path for route in iter_route_contexts(app.routes)}

    assert paths(create_demo_app(URL)) - paths(create_app(make_settings())) == {"/demo"}


def test_no_key_gets_into_the_demo(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HUBSPOT_ACCESS_TOKEN", "SLACK_BOT_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "a real key")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    settings = demo_settings(URL)
    keys = (settings.hubspot_access_token, settings.slack_bot_token, settings.anthropic_api_key)
    assert keys == (None, None, None)
    assert settings.llm_provider == "ollama"
    assert settings.calls_webhook_secrets != demo_settings(URL).calls_webhook_secrets


async def test_the_saved_answers_are_about_the_sample_calls_only() -> None:
    calls = sample_calls()
    assert len(calls) == 16
    model = SavedAnswers({said_in(payload): answer for payload, answer in calls})

    def asked(user: str) -> LlmRequest:
        return LlmRequest("m", "s", user, output_schema={}, max_tokens=1, effort="low")

    payload, answer = calls[3]
    reply = await model.complete(asked(f"Title: x\n<transcript>\n{said_in(payload)}\n"))
    assert (reply.text, reply.model) == (answer.attempts[-1].text, "qwen3:4b")
    with pytest.raises(LlmPermanentError):  # so code writes the follow-up email
        await model.complete(asked("Write an email."))
