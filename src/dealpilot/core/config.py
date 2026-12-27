"""Application settings. Everything comes from environment variables (or .env in dev)."""

from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _split_csv(value: object) -> object:
    # NoDecode stops pydantic-settings from expecting JSON, so "a,b" arrives as a string.
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Contains a password: repr=False keeps it out of logs and tracebacks.
    database_url: str = Field(
        default="postgresql+asyncpg://dealpilot:dealpilot@localhost:5432/dealpilot", repr=False
    )
    log_level: str = "INFO"

    # Webhooks. Several secrets per source allow rotation: sign with the first,
    # accept any of them until the old one is removed.
    calls_webhook_secrets: Annotated[list[SecretStr], NoDecode] = Field(default_factory=list)
    emails_webhook_secrets: Annotated[list[SecretStr], NoDecode] = Field(default_factory=list)
    webhook_tolerance_seconds: int = 300
    webhook_max_body_bytes: int = 2_000_000

    # Email domains that belong to "us" (the seller); everything else is a prospect.
    internal_email_domains: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["complyco.example"]
    )

    # Worker / job queue
    worker_concurrency: int = 4
    worker_poll_interval_seconds: float = 1.0
    job_lease_seconds: int = 300
    job_max_attempts: int = 5
    job_backoff_base_seconds: float = 2.0
    job_backoff_cap_seconds: float = 300.0

    # LLM provider: "anthropic" (Claude API, production) or "ollama" (local model, free,
    # for development). Everything else in the pipeline is the same for both.
    llm_provider: Literal["anthropic", "ollama"] = "anthropic"

    # Claude API. The key is optional: when unset, the SDK finds credentials itself (the
    # ANTHROPIC_API_KEY environment variable or an `ant auth login` profile). Setting it here
    # also makes a key in .env work for commands run on the host, which pydantic-settings
    # doesn't export to the environment. SecretStr keeps it out of logs and reprs.
    anthropic_api_key: SecretStr | None = None
    extraction_model: str = "claude-haiku-5-5"  # the Claude model, when provider=anthropic

    # Ollama (provider=ollama). num_ctx is the model's context window (prompt + answer); it
    # costs GPU memory, so it is kept modest for a 4 GB card.
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:4b"
    ollama_num_ctx: int = 16_384
    ollama_reserved_output_tokens: int = 4_096  # part of num_ctx kept free for the answer
    ollama_timeout_seconds: float = 1200.0  # measured ~6-7 min per extraction on a 4 GB GPU
    ollama_think: bool | None = False  # reasoning mode; off is much faster on a small GPU

    # Extraction (M2)
    extraction_prompt_version: str = "extract.v2"  # file agents/prompts/extract_v2.md
    extraction_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    extraction_max_output_tokens: int = 16_000  # per API call, thinking included
    extraction_max_input_tokens: int = 150_000  # refuse longer transcripts (no chunking)
    extraction_max_attempts: int = 3  # API calls per run when output fails validation
    extraction_budget_usd: Decimal = Decimal("1.00")  # hard cap per extraction run
    # Server-side fallback model on a refusal, where the model offers one (Haiku 5.5 doesn't).
    extraction_refusal_fallback: bool = True

    # Follow-up emails (M5). The same model and provider as extraction; far less text.
    follow_up_prompt_version: str = "follow_up.v1"
    follow_up_max_output_tokens: int = 2_000
    follow_up_max_attempts: int = 3
    follow_up_budget_usd: Decimal = Decimal("0.20")  # hard cap per email

    # Change proposals (M3). Low-risk changes (filling an empty field, adding to a set) at or
    # above this confidence are applied without asking; everything else goes to a human.
    auto_apply_enabled: bool = True
    auto_apply_min_confidence: float = 0.85

    # Slack (M3). Without a bot token, review requests are only logged; decisions can still
    # be made with `dealpilot review` (which sends signed Slack payloads to our endpoint).
    slack_bot_token: SecretStr | None = None
    slack_signing_secret: SecretStr | None = None
    slack_api_base_url: str = "https://slack.com/api"
    # Where reviews go when the deal owner has no linked Slack user.
    slack_default_channel: str | None = None
    # May decide any deal's changes (besides the deal owner), in Slack and on the web.
    slack_admin_user_ids: Annotated[list[str], NoDecode] = Field(default_factory=list)
    slack_timestamp_tolerance_seconds: int = 300

    # HubSpot (M4). Without an access token the outbox relay doesn't run (events wait in the
    # outbox) and webhooks about synced deals can't be processed.
    hubspot_access_token: SecretStr | None = None  # the app's static access token
    # The app's client secret: HubSpot signs webhooks with it (signature v3). Several are
    # accepted, for rotation.
    hubspot_client_secrets: Annotated[list[SecretStr], NoDecode] = Field(default_factory=list)
    # The exact public URL HubSpot posts webhooks to (the app's targetUrl). The signature
    # covers it, and behind a tunnel the URL our server sees is not the one HubSpot called.
    hubspot_webhook_url: str | None = None
    hubspot_portal_id: int | None = None  # webhook events from any other portal are ignored
    hubspot_api_base_url: str = "https://api.hubapi.com"
    hubspot_api_version: str = "2026-09"  # date-based API version, in every path
    hubspot_timeout_seconds: float = 10.0
    hubspot_webhook_tolerance_seconds: int = 300  # HubSpot: reject requests older than 5 min
    hubspot_max_retry_after_seconds: float = 900.0  # cap on any wait HubSpot asks for

    # Outbox relay (M4): delivers approved changes to HubSpot, in order per deal.
    outbox_relay_concurrency: int = 2
    outbox_lease_seconds: int = 120  # a few HTTP calls at most; a dead relay's event frees up
    outbox_max_failures: int = 12  # dead after this many failed attempts (429s don't count)
    outbox_backoff_base_seconds: float = 2.0
    outbox_backoff_cap_seconds: float = 600.0

    # Used by the simulator CLI to know where to send webhooks.
    api_base_url: str = "http://localhost:8000"

    @field_validator(
        "calls_webhook_secrets",
        "emails_webhook_secrets",
        "internal_email_domains",
        "slack_admin_user_ids",
        "hubspot_client_secrets",
        mode="before",
    )
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("internal_email_domains")
    @classmethod
    def _lower_domains(cls, value: list[str]) -> list[str]:
        return [d.lower() for d in value]

    @property
    def llm_model(self) -> str:
        """The model name to send to the active provider."""
        return self.ollama_model if self.llm_provider == "ollama" else self.extraction_model

    @field_validator(
        "anthropic_api_key",
        "slack_bot_token",
        "slack_signing_secret",
        "slack_default_channel",
        "hubspot_access_token",
        "hubspot_webhook_url",
        "hubspot_portal_id",
        mode="before",
    )
    @classmethod
    def _empty_key_is_unset(cls, value: object) -> object:
        # "KEY=" in .env means "not set", not a secret that is the empty string (which would
        # fail every call, or worse, make an empty signing secret "valid").
        return None if isinstance(value, str) and not value.strip() else value


@lru_cache
def get_settings() -> Settings:
    return Settings()
