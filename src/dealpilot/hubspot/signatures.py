"""Verify that a webhook request really comes from HubSpot (signature v3).

HubSpot sends
    X-HubSpot-Signature-v3     = base64(HMAC_SHA256(client_secret, method + uri + body + timestamp))
    X-HubSpot-Request-Timestamp  milliseconds since the epoch
and we reject anything older than 5 minutes (also anything as far in the future).

- uri is the full URL HubSpot called, https://host/path?query. We take it from settings
  (HUBSPOT_WEBHOOK_URL), not from the request: behind a tunnel or proxy our server sees
  http://localhost:8000/..., while HubSpot signed the public https URL.
- HubSpot decodes a few percent-encoded characters in the query before signing, so we do
  the same (normalize_uri).
- body is the raw bytes as received. Parsing and re-serializing the JSON could change them.
- Signing the timestamp means a captured request can't be replayed later with a fresh one.
https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/request-validation
"""

import base64
import hashlib
import hmac
from collections.abc import Sequence

SIGNATURE_HEADER = "X-HubSpot-Signature-v3"
TIMESTAMP_HEADER = "X-HubSpot-Request-Timestamp"

# Characters HubSpot decodes in the request URI before signing (its validation docs).
_DECODED = {
    "%3A": ":", "%2F": "/", "%3F": "?", "%40": "@", "%21": "!", "%24": "$",
    "%27": "'", "%28": "(", "%29": ")", "%2A": "*", "%2C": ",", "%3B": ";",
}  # fmt: skip


class HubSpotSignatureError(Exception):
    """The request is not authentic. The message says why (logged, never returned)."""


def normalize_uri(uri: str) -> str:
    base, question_mark, query = uri.split("#", 1)[0].partition("?")
    for encoded, char in _DECODED.items():
        query = query.replace(encoded, char)
    return base + question_mark + query


def sign(secret: str, method: str, uri: str, body: bytes, timestamp_ms: int) -> str:
    message = f"{method.upper()}{normalize_uri(uri)}".encode() + body + str(timestamp_ms).encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def verify(
    *,
    secrets: Sequence[str],
    method: str,
    uri: str,
    body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    now_ms: int,
    tolerance_seconds: int,
) -> None:
    """Raise HubSpotSignatureError unless one of `secrets` produced the signature.

    Several secrets: during a client-secret rotation, requests may be signed with either.
    """
    if not secrets:
        raise HubSpotSignatureError("no HubSpot client secret configured")
    if not signature_header or not timestamp_header:
        raise HubSpotSignatureError("missing signature headers")
    try:
        timestamp = int(timestamp_header)
    except ValueError:
        raise HubSpotSignatureError("malformed timestamp") from None
    if abs(now_ms - timestamp) > tolerance_seconds * 1000:
        raise HubSpotSignatureError("timestamp outside tolerance")
    for secret in secrets:
        # compare_digest: constant time, so response timing reveals nothing about the MAC.
        if hmac.compare_digest(sign(secret, method, uri, body, timestamp), signature_header):
            return
    raise HubSpotSignatureError("signature mismatch")
