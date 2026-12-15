import json
from typing import Any

import pytest
from pydantic import ValidationError

from dealpilot.hubspot.events import HubSpotEvent, parse_batch


def event(**overrides: Any) -> dict[str, Any]:
    return {
        "eventId": 3816279340,
        "subscriptionId": 25,
        "portalId": 33,
        "appId": 1160452,
        "occurredAt": 1_765_800_000_000,
        "subscriptionType": "deal.propertyChange",
        "attemptNumber": 0,
        "objectId": 1246965,
        "propertyName": "dealpilot_budget_max_eur",
        "propertyValue": "40000",
        "changeSource": "CRM_UI",
        "sourceId": "userId:864745280",
    } | overrides


def body(*events: dict[str, Any]) -> bytes:
    return json.dumps(list(events)).encode()


def test_a_retry_stores_the_same_bytes_under_the_same_key() -> None:
    [(first, stored)] = parse_batch(body(event()))
    [(retry, stored_again)] = parse_batch(body(event(attemptNumber=3)))
    assert first.key() == retry.key()
    assert stored == stored_again  # attemptNumber is not part of the event
    assert b"attemptNumber" not in stored


def test_our_own_writes_are_recognized_by_the_app_id() -> None:
    assert HubSpotEvent.model_validate(event(sourceId="1160452")).is_our_own_write
    assert not HubSpotEvent.model_validate(event()).is_our_own_write  # a person
    assert not HubSpotEvent.model_validate(event(appId=None, sourceId=None)).is_our_own_write


def test_unknown_fields_are_kept() -> None:
    [(_, stored)] = parse_batch(body(event(changeFlag="NEW")))
    assert json.loads(stored)["changeFlag"] == "NEW"


def test_events_differing_in_any_identity_part_get_different_keys() -> None:
    keys = {
        HubSpotEvent.model_validate(e).key()
        for e in (
            event(),
            event(eventId=1),
            event(objectId=2),
            event(propertyName="hs_next_step"),
            event(occurredAt=1),
            event(portalId=34),
        )
    }
    assert len(keys) == 6


@pytest.mark.parametrize(
    ("overrides", "is_deal_change"),
    [
        ({}, True),
        ({"subscriptionType": None, "eventType": "deal.propertyChange"}, True),  # docs example
        ({"subscriptionType": "object.propertyChange", "objectTypeId": "0-3"}, True),
        ({"subscriptionType": "object.propertyChange", "objectTypeId": "0-1"}, False),  # contact
        ({"subscriptionType": "deal.creation", "propertyName": None}, False),
        ({"subscriptionType": "contact.propertyChange"}, False),
    ],
)
def test_deal_property_changes_in_both_formats(
    overrides: dict[str, Any], is_deal_change: bool
) -> None:
    assert HubSpotEvent.model_validate(event(**overrides)).is_deal_property_change is is_deal_change


@pytest.mark.parametrize(
    "bad",
    [b"{not json", b'{"eventId": 1}', body({"eventId": 1, "portalId": 33}), b'["x"]'],
    ids=["not json", "not an array", "missing fields", "not objects"],
)
def test_anything_else_is_refused(bad: bytes) -> None:
    with pytest.raises((ValidationError, ValueError)):
        parse_batch(bad)
