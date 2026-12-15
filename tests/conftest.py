from pathlib import Path

import pytest
from pydantic import SecretStr

from dealpilot.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = REPO_ROOT / "data" / "synthetic" / "fixtures"

CALLS_SECRET = "test-calls-secret"
EMAILS_SECRET = "test-emails-secret"
SLACK_SECRET = "test-slack-secret"
HUBSPOT_SECRET = "test-hubspot-client-secret"
HUBSPOT_WEBHOOK_URL = "https://dealpilot.example/webhooks/hubspot"
HUBSPOT_PORTAL = 4242
HUBSPOT_APP = 7  # the app whose token we use; HubSpot names it as the source of our writes


def make_settings(
    database_url: str = "postgresql+asyncpg://unused/unused", /, **overrides: object
) -> Settings:
    values: dict[str, object] = {
        "database_url": database_url,
        "calls_webhook_secrets": [SecretStr(CALLS_SECRET)],
        "emails_webhook_secrets": [SecretStr(EMAILS_SECRET)],
        "internal_email_domains": ["complyco.example"],
        "job_backoff_base_seconds": 1.0,
        "job_max_attempts": 3,
        "log_level": "INFO",
        "slack_signing_secret": SecretStr(SLACK_SECRET),
        "hubspot_client_secrets": [SecretStr(HUBSPOT_SECRET)],
        "hubspot_webhook_url": HUBSPOT_WEBHOOK_URL,
        "hubspot_portal_id": HUBSPOT_PORTAL,
    }
    values.update(overrides)
    # _env_file=None: tests never read the developer's .env.
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.fixture
def unit_settings() -> Settings:
    return make_settings()
