"""Application settings. Everything comes from environment variables (or .env in dev)."""

from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _split_csv(value: object) -> object:
    # NoDecode stops pydantic-settings from expecting JSON, so "a,b" arrives as a string.
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://dealpilot:dealpilot@localhost:5432/dealpilot"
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

    # Used by the simulator CLI to know where to send webhooks.
    api_base_url: str = "http://localhost:8000"

    @field_validator(
        "calls_webhook_secrets", "emails_webhook_secrets", "internal_email_domains", mode="before"
    )
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("internal_email_domains")
    @classmethod
    def _lower_domains(cls, value: list[str]) -> list[str]:
        return [d.lower() for d in value]


@lru_cache
def get_settings() -> Settings:
    return Settings()
