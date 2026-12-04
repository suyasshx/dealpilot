"""HMAC webhook signatures (the scheme Stripe/Slack-style providers use).

The sender computes   v1=hex(HMAC_SHA256(secret, f"{timestamp}." + raw_body))
and sends it with the timestamp in headers. Signing the timestamp together with the body
means an attacker who captured a request can't replay it later with a fresh timestamp:
changing the timestamp breaks the signature, and an old timestamp falls outside the
tolerance window.
"""

import hashlib
import hmac
from collections.abc import Sequence

TIMESTAMP_HEADER = "X-DealPilot-Timestamp"
SIGNATURE_HEADER = "X-DealPilot-Signature"
SCHEME = "v1"


class SignatureError(Exception):
    """The request is not authentic. The message says why (logged, never returned)."""


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"{SCHEME}={mac.hexdigest()}"


def verify(
    *,
    secrets: Sequence[str],
    timestamp_header: str | None,
    signature_header: str | None,
    body: bytes,
    now: int,
    tolerance_seconds: int,
) -> None:
    """Raise SignatureError unless one of `secrets` produced one of the header's signatures.

    Several secrets on our side and several signatures in the header both exist for key
    rotation: during the overlap either side may still be using the old key.
    """
    if not secrets:
        raise SignatureError("no webhook secret configured")
    if not timestamp_header or not signature_header:
        raise SignatureError("missing signature headers")
    try:
        timestamp = int(timestamp_header)
    except ValueError:
        raise SignatureError("malformed timestamp") from None
    # abs(): reject timestamps too far in the future as well as too old.
    if abs(now - timestamp) > tolerance_seconds:
        raise SignatureError("timestamp outside tolerance")

    prefix = f"{SCHEME}="
    candidates = [
        part.strip().removeprefix(prefix)
        for part in signature_header.split(",")
        if part.strip().startswith(prefix)
    ]
    if not candidates:
        raise SignatureError(f"no {SCHEME} signature in header")

    for secret in secrets:
        expected = sign(secret, timestamp, body).removeprefix(prefix)
        # compare_digest: constant time, so response timing leaks nothing about the MAC.
        if any(hmac.compare_digest(expected, candidate) for candidate in candidates):
            return
    raise SignatureError("signature mismatch")
