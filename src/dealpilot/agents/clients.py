"""Pick the LLM provider from settings (LLM_PROVIDER=anthropic | ollama)."""

from dealpilot.agents.claude import AnthropicLlmClient
from dealpilot.agents.llm import LlmClient
from dealpilot.agents.ollama import OllamaLlmClient
from dealpilot.core.config import Settings


def build_llm_client(settings: Settings, *, sdk_retries: int = 3) -> LlmClient:
    """sdk_retries: how often the Claude SDK repeats a failed request by itself."""
    if settings.llm_provider == "ollama":
        return OllamaLlmClient(
            base_url=settings.ollama_base_url,
            num_ctx=settings.ollama_num_ctx,
            reserved_output_tokens=settings.ollama_reserved_output_tokens,
            timeout_seconds=settings.ollama_timeout_seconds,
            think=settings.ollama_think,
        )
    return AnthropicLlmClient(api_key=settings.anthropic_api_key, max_retries=sdk_retries)
