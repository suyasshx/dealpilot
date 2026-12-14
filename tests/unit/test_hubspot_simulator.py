import json
import random
import time

import pytest

from dealpilot.cli.hubspot import build_scenarios
from dealpilot.hubspot.events import parse_batch
from dealpilot.hubspot.signatures import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    HubSpotSignatureError,
    verify,
)
from tests.conftest import HUBSPOT_SECRET, HUBSPOT_WEBHOOK_URL, make_settings


def authentic(headers: dict[str, str], body: bytes) -> bool:
    try:
        verify(
            secrets=[HUBSPOT_SECRET],
            method="POST",
            uri=HUBSPOT_WEBHOOK_URL,
            body=body,
            signature_header=headers.get(SIGNATURE_HEADER),
            timestamp_header=headers.get(TIMESTAMP_HEADER),
            now_ms=int(time.time() * 1000),
            tolerance_seconds=300,
        )
    except HubSpotSignatureError:
        return False
    return True


def test_scenarios_are_signed_exactly_when_they_should_pass() -> None:
    settings = make_settings()
    for d in build_scenarios(settings, random.Random(1)):
        if d.expect_status in (200, 400, 413):  # these get past the signature check
            assert authentic(d.headers, d.body), d.name
        else:
            assert not authentic(d.headers, d.body), d.name
        if d.expect_status == 413:
            assert len(d.body) > settings.webhook_max_body_bytes


def test_retried_and_rebatched_deliveries_repeat_the_same_event() -> None:
    [one, retry, rebatched] = build_scenarios(make_settings(), random.Random(1))[:3]
    keys = [[e.key() for e, _ in parse_batch(d.body)] for d in (one, retry, rebatched)]
    assert keys[0] == keys[1]
    assert keys[2][0] == keys[0][0]
    assert len(set(keys[2])) == 2
    assert [json.loads(d.body)[0]["attemptNumber"] for d in (one, retry, rebatched)] == [0, 1, 2]


def test_the_simulator_needs_the_hubspot_settings() -> None:
    import typer

    with pytest.raises(typer.BadParameter, match="HUBSPOT_CLIENT_SECRETS"):
        build_scenarios(make_settings(hubspot_client_secrets=[]))
