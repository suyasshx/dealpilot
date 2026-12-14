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


def slack_click(
    action_id: str, value: str, user: str, trigger: str | None = None
) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": trigger or f"t-{action_id}-{value}-{user}",
        "user": {"id": user},
        "response_url": "https://hooks.slack.com/actions/T1/B1/x",
        "token": "legacy-verification-token",
        "actions": [{"action_id": action_id, "value": value}],
    }


def slack_edit(change_id: str, typed: str, user: str, trigger: str = "t-edit") -> dict[str, Any]:
    from dealpilot.slack.blocks import EDIT_ACTION, EDIT_BLOCK, EDIT_CALLBACK

    return {
        "type": "view_submission",
        "trigger_id": trigger,
        "user": {"id": user},
        "view": {
            "callback_id": EDIT_CALLBACK,
            "private_metadata": change_id,
            "state": {"values": {EDIT_BLOCK: {EDIT_ACTION: {"value": typed}}}},
        },
    }


async def slack_post(
    client: AsyncClient, payload: dict[str, Any], *, secret: str | None = None
) -> Response:
    import time
    from urllib.parse import urlencode

    from dealpilot.slack.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
    from tests.conftest import SLACK_SECRET

    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = int(time.time())
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret or SLACK_SECRET, ts, body),
    }
    return await client.post("/slack/interactions", content=body, headers=headers)
