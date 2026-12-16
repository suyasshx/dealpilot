"""Decide from the terminal exactly as Slack would: a signed interaction payload, sent to our
own POST /slack/interactions. So the full path runs (signature check, authorization,
decision, outbox) without a Slack workspace."""

import json
import time
import uuid
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
import typer

from dealpilot.core.config import Settings
from dealpilot.slack.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign

AsOpt = Annotated[str | None, typer.Option("--as", help="Slack user id of the reviewer.")]


def reviewer(settings: Settings, given: str | None) -> str:
    if given:
        return given
    if settings.slack_admin_user_ids:
        return settings.slack_admin_user_ids[0]
    raise typer.BadParameter("pass --as SLACK_USER_ID (or set SLACK_ADMIN_USER_IDS)")


def click(action_id: str, value: str, user: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": f"cli.{uuid.uuid4().hex}",
        "user": {"id": user},
        "actions": [{"action_id": action_id, "value": value}],
    }


def submit(callback_id: str, metadata: str, inputs: dict[str, str], user: str) -> dict[str, Any]:
    """A modal, submitted. inputs: block id -> what was typed (every input is called "input")."""
    return {
        "type": "view_submission",
        "trigger_id": f"cli.{uuid.uuid4().hex}",
        "user": {"id": user},
        "view": {
            "callback_id": callback_id,
            "private_metadata": metadata,
            "state": {
                "values": {
                    block: {"input": {"type": "plain_text_input", "value": value}}
                    for block, value in inputs.items()
                }
            },
        },
    }


def send(settings: Settings, payload: dict[str, Any]) -> httpx.Response:
    if settings.slack_signing_secret is None:
        raise typer.BadParameter("SLACK_SIGNING_SECRET is not set (see .env.example)")
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = int(time.time())
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(settings.slack_signing_secret.get_secret_value(), ts, body),
    }
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        return client.post("/slack/interactions", content=body, headers=headers)


def report(response: httpx.Response) -> None:
    body = response.text.strip()
    typer.echo(f"{response.status_code} {body}" if body else str(response.status_code))
    if response.status_code != 200:
        raise typer.Exit(code=1)
