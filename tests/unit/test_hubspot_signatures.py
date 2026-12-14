import base64
import hashlib
import hmac

import pytest

from dealpilot.hubspot.signatures import HubSpotSignatureError, normalize_uri, sign, verify

SECRET = "client-secret-0f1e2d"
URI = "https://dealpilot.example/webhooks/hubspot"
BODY = b'[{"eventId":1,"subscriptionType":"deal.propertyChange","objectId":123}]'
NOW_MS = 1_800_000_000_000


def check(**overrides: object) -> None:
    args: dict[str, object] = {
        "secrets": [SECRET],
        "method": "POST",
        "uri": URI,
        "body": BODY,
        "signature_header": sign(SECRET, "POST", URI, BODY, NOW_MS),
        "timestamp_header": str(NOW_MS),
        "now_ms": NOW_MS,
        "tolerance_seconds": 300,
    }
    verify(**(args | overrides))  # type: ignore[arg-type]


def test_matches_hubspots_documented_formula() -> None:
    # base64(HMAC_SHA256(secret, method + uri + body + timestamp)), computed independently.
    message = b"POST" + URI.encode() + BODY + str(NOW_MS).encode()
    expected = base64.b64encode(hmac.new(SECRET.encode(), message, hashlib.sha256).digest())
    assert sign(SECRET, "POST", URI, BODY, NOW_MS) == expected.decode()
    check()


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"body": BODY.replace(b"123", b"124")}, "mismatch"),
        ({"uri": "https://evil.example/webhooks/hubspot"}, "mismatch"),  # the URL is signed
        ({"method": "PUT"}, "mismatch"),
        ({"secrets": ["other-secret"]}, "mismatch"),
        ({"now_ms": NOW_MS + 300_001}, "tolerance"),  # milliseconds: 5 min and 1 ms late
        ({"now_ms": NOW_MS - 300_001}, "tolerance"),  # or that far in the future
        ({"timestamp_header": None}, "missing"),
        ({"signature_header": ""}, "missing"),
        ({"timestamp_header": "yesterday"}, "malformed"),
        ({"secrets": []}, "no HubSpot client secret"),
    ],
)
def test_bad_requests_are_rejected(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(HubSpotSignatureError, match=reason):
        check(**overrides)


def test_a_replayed_request_with_a_new_timestamp_fails() -> None:
    later = NOW_MS + 600_000
    with pytest.raises(HubSpotSignatureError, match="mismatch"):
        check(timestamp_header=str(later), now_ms=later)  # old signature, fresh timestamp


def test_any_configured_secret_works_during_rotation() -> None:
    check(secrets=["new-secret", SECRET])


def test_hubspots_listed_characters_are_decoded_in_the_query_only() -> None:
    assert normalize_uri("https://x.example/a%3Ab?when=12%3A30&who=%40me%2Cyou#frag") == (
        "https://x.example/a%3Ab?when=12:30&who=@me,you"
    )
    signed = sign(SECRET, "POST", f"{URI}?ref=a%3Ab", BODY, NOW_MS)
    check(uri=f"{URI}?ref=a:b", signature_header=signed)
