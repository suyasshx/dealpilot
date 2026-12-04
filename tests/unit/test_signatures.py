import pytest

from dealpilot.ingestion.signatures import SignatureError, sign, verify

SECRET = "s3cret"
BODY = b'{"event_type": "call.completed"}'
NOW = 1_800_000_000


def check(
    *,
    secrets: list[str] | None = None,
    timestamp: str | None = str(NOW),
    signature: str | None = None,
    body: bytes = BODY,
    now: int = NOW,
) -> None:
    verify(
        secrets=[SECRET] if secrets is None else secrets,
        timestamp_header=timestamp,
        signature_header=sign(SECRET, NOW, BODY) if signature is None else signature,
        body=body,
        now=now,
        tolerance_seconds=300,
    )


def test_valid_signature_passes() -> None:
    check()


def test_sign_is_deterministic_and_versioned() -> None:
    assert sign(SECRET, NOW, BODY) == sign(SECRET, NOW, BODY)
    assert sign(SECRET, NOW, BODY).startswith("v1=")


def test_tampered_body_fails() -> None:
    with pytest.raises(SignatureError, match="mismatch"):
        check(body=BODY + b" ")


def test_wrong_secret_fails() -> None:
    with pytest.raises(SignatureError, match="mismatch"):
        check(secrets=["other"])


def test_timestamp_is_part_of_the_signature() -> None:
    # Replaying a captured request with a fresh timestamp must not work.
    with pytest.raises(SignatureError, match="mismatch"):
        check(timestamp=str(NOW + 10), now=NOW + 10)


@pytest.mark.parametrize("skew", [301, -301, 10_000])
def test_timestamp_outside_tolerance_fails(skew: int) -> None:
    with pytest.raises(SignatureError, match="tolerance"):
        check(now=NOW + skew)


@pytest.mark.parametrize("skew", [0, 300, -300])
def test_timestamp_at_tolerance_edge_passes(skew: int) -> None:
    check(now=NOW + skew)


def test_rotation_old_secret_still_accepted() -> None:
    check(secrets=["new-secret", SECRET])


def test_header_with_several_signatures_matches_any() -> None:
    check(signature=f"v1=deadbeef, {sign(SECRET, NOW, BODY)}")


@pytest.mark.parametrize(
    ("timestamp", "signature", "reason"),
    [
        (None, "v1=abc", "missing"),
        (str(NOW), "", "missing"),
        ("yesterday", "v1=abc", "malformed timestamp"),
        (str(NOW), "v0=abc", "no v1 signature"),
    ],
)
def test_malformed_headers_fail(timestamp: str | None, signature: str, reason: str) -> None:
    with pytest.raises(SignatureError, match=reason):
        check(timestamp=timestamp, signature=signature)


def test_no_configured_secret_fails_closed() -> None:
    with pytest.raises(SignatureError, match="no webhook secret"):
        check(secrets=[])
