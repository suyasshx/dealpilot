"""Verify that a request really comes from Slack.

Slack signs every request: X-Slack-Signature = "v0=" + hex(HMAC_SHA256(signing_secret,
"v0:{X-Slack-Request-Timestamp}:{raw body}")). Same idea as our own webhooks: the timestamp
is inside the signature and must be recent, so a captured request can't be replayed.
https://api.slack.com/authentication/verifying-requests-from-slack
"""

import hashlib
import hmac

TIMESTAMP_HEADER = "X-Slack-Request-Timestamp"
SIGNATURE_HEADER = "X-Slack-Signature"


class SlackSignatureError(Exception):
    pass


def sign(secret: str, timestamp: int, body: bytes) -> str:
    base = f"v0:{timestamp}:".encode() + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def verify(
    *,
    secret: str | None,
    timestamp_header: str | None,
    signature_header: str | None,
    body: bytes,
    now: int,
    tolerance_seconds: int,
) -> None:
    if not secret:
        raise SlackSignatureError("no Slack signing secret configured")
    if not timestamp_header or not signature_header:
        raise SlackSignatureError("missing Slack signature headers")
    try:
        timestamp = int(timestamp_header)
    except ValueError:
        raise SlackSignatureError("malformed timestamp") from None
    if abs(now - timestamp) > tolerance_seconds:
        raise SlackSignatureError("timestamp outside tolerance")
    if not hmac.compare_digest(sign(secret, timestamp, body), signature_header):
        raise SlackSignatureError("signature mismatch")
