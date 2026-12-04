import json
from typing import Any

from httpx import AsyncClient, Response

from dealpilot.cli.simulate import signed_headers
from tests.conftest import CALLS_SECRET, EMAILS_SECRET, FIXTURES_DIR


def fixture_payload(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return data


async def post_payload(
    client: AsyncClient,
    payload: dict[str, Any],
    *,
    key: str,
    secret: str | None = None,
    body: bytes | None = None,
) -> Response:
    is_call = payload["event_type"] == "call.completed"
    path = "/webhooks/calls" if is_call else "/webhooks/emails"
    secret = secret or (CALLS_SECRET if is_call else EMAILS_SECRET)
    body = body if body is not None else json.dumps(payload).encode()
    return await client.post(path, content=body, headers=signed_headers(secret, body, key=key))
