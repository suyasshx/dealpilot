"""The HubSpot app config (hubspot/, uploaded with `hs project upload`) matches the code."""

import json
from typing import Any

from dealpilot.hubspot.mapping import DEAL_FIELDS
from tests.conftest import REPO_ROOT

APP_DIR = REPO_ROOT / "hubspot"


def load(relative: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((APP_DIR / relative).read_text(encoding="utf-8"))
    return data


def test_every_mapped_property_has_an_active_webhook_subscription() -> None:
    # A field DealPilot syncs but HubSpot never reports would silently miss human edits.
    config = load("src/app/webhooks/webhooks-hsmeta.json")["config"]
    subscriptions = config["subscriptions"]["legacyCrmObjects"]
    assert {s["subscriptionType"] for s in subscriptions} == {"deal.propertyChange"}
    assert all(s["active"] for s in subscriptions)
    assert sorted(s["propertyName"] for s in subscriptions) == sorted(
        m.property for m in DEAL_FIELDS.values()
    )
    assert config["settings"]["targetUrl"].endswith("/webhooks/hubspot")


def test_the_app_is_a_single_account_static_token_app_with_the_scopes_we_use() -> None:
    config = load("src/app/app-hsmeta.json")["config"]
    assert config["distribution"] == "private"
    assert config["auth"]["type"] == "static"
    scopes = set(config["auth"]["requiredScopes"])
    for obj in ("deals", "companies"):
        for scope in (f"crm.objects.{obj}.read", f"crm.objects.{obj}.write",
                      f"crm.schemas.{obj}.read", f"crm.schemas.{obj}.write"):  # fmt: skip
            assert scope in scopes
    assert load("hsproject.json")["platformVersion"] == "2026.09"
