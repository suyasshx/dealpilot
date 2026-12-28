from dealpilot.core.config import Settings
from tests.conftest import REPO_ROOT, make_settings


def test_secrets_stay_out_of_the_settings_repr() -> None:
    settings = make_settings("postgresql+asyncpg://app:db-password@db/dealpilot")

    assert "db-password" not in repr(settings)
    for secret in (*settings.hubspot_client_secrets, *settings.calls_webhook_secrets):
        assert secret.get_secret_value() not in repr(settings)


def test_the_example_settings_open_no_door() -> None:
    """They are public: a secret in there would let everybody send calls and approve changes."""
    example = Settings(_env_file=REPO_ROOT / ".env.example")
    assert example.calls_webhook_secrets == example.emails_webhook_secrets == []
    assert example.slack_signing_secret is None
    assert example.hubspot_client_secrets == []
