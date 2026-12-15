from tests.conftest import make_settings


def test_secrets_stay_out_of_the_settings_repr() -> None:
    settings = make_settings("postgresql+asyncpg://app:db-password@db/dealpilot")

    assert "db-password" not in repr(settings)
    for secret in (*settings.hubspot_client_secrets, *settings.calls_webhook_secrets):
        assert secret.get_secret_value() not in repr(settings)
