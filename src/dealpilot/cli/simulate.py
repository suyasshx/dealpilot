"""Webhook simulator: plays the call recorder / email gateway against a running API.

dealpilot simulate list
dealpilot simulate send brandt_discovery_call --times 2
dealpilot simulate scenarios      # good, duplicate and bad deliveries; exits 1 on any surprise
"""

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from dealpilot.core.config import Settings, get_settings
from dealpilot.ingestion.signatures import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign

app = typer.Typer(help="Fire webhooks at the API, including duplicates and bad ones.")

DEFAULT_FIXTURES = Path(__file__).resolve().parents[3] / "data" / "synthetic" / "fixtures"
ROUTES = {  # payload event_type -> (endpoint path, settings field with the secrets)
    "call.completed": ("/webhooks/calls", "calls_webhook_secrets"),
    "email.message": ("/webhooks/emails", "emails_webhook_secrets"),
}

FixturesOpt = Annotated[Path, typer.Option(help="Directory of fixture JSON payloads.")]


@dataclass
class Delivery:
    name: str
    path: str
    body: bytes
    headers: dict[str, str]
    expect_status: int
    expect_duplicate: bool | None = None
    result: dict[str, Any] = field(default_factory=dict)


def load_fixtures(directory: Path) -> dict[str, dict[str, Any]]:
    return {
        p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))
    }


def _secret(settings: Settings, payload: dict[str, Any]) -> tuple[str, str]:
    path, secrets_attr = ROUTES[payload["event_type"]]
    secrets = getattr(settings, secrets_attr)
    if not secrets:
        raise typer.BadParameter(f"{secrets_attr.upper()} is not set (see .env.example)")
    return path, secrets[0].get_secret_value()


def signed_headers(
    secret: str, body: bytes, *, key: str | None, timestamp: int | None = None
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret, ts, body),
    }
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _new_key() -> str:
    return f"sim-{uuid.uuid4().hex[:16]}"


def build_scenarios(settings: Settings, fixtures: dict[str, dict[str, Any]]) -> list[Delivery]:
    deliveries: list[Delivery] = []
    first_call: tuple[str, dict[str, Any]] | None = None

    for name, payload in fixtures.items():
        path, secret = _secret(settings, payload)
        body = json.dumps(payload).encode()
        key = _new_key()
        deliveries.append(
            Delivery(
                f"{name}: valid", path, body, signed_headers(secret, body, key=key), 202, False
            )
        )
        if first_call is None and payload["event_type"] == "call.completed":
            first_call = (name, payload)
            edited = json.dumps({**payload, "title": "edited"}).encode()
            deliveries += [
                Delivery(
                    f"{name}: retry, same key",
                    path,
                    body,
                    signed_headers(secret, body, key=key),
                    202,
                    True,
                ),
                Delivery(
                    f"{name}: same key, different body",
                    path,
                    edited,
                    signed_headers(secret, edited, key=key),
                    409,
                ),
            ]

    if first_call is None:
        return deliveries
    name, payload = first_call
    path, secret = _secret(settings, payload)
    body = json.dumps(payload).encode()
    no_transcript = json.dumps({k: v for k, v in payload.items() if k != "transcript"}).encode()
    oversized = b"x" * (settings.webhook_max_body_bytes + 1)
    deliveries += [
        Delivery(
            "wrong secret", path, body, signed_headers("not-the-secret", body, key=_new_key()), 401
        ),
        Delivery(
            "stale timestamp (1h old)",
            path,
            body,
            signed_headers(secret, body, key=_new_key(), timestamp=int(time.time()) - 3600),
            401,
        ),
        Delivery(
            "missing signature headers",
            path,
            body,
            {"Content-Type": "application/json", "Idempotency-Key": _new_key()},
            401,
        ),
        Delivery(
            "tampered body (signed original)",
            path,
            body.replace(b"call", b"cal1", 1),
            signed_headers(secret, body, key=_new_key()),
            401,
        ),
        Delivery(
            "missing idempotency key", path, body, signed_headers(secret, body, key=None), 400
        ),
        Delivery(
            "signed malformed JSON",
            path,
            b"{not json",
            signed_headers(secret, b"{not json", key=_new_key()),
            422,
        ),
        Delivery(
            "signed, transcript missing",
            path,
            no_transcript,
            signed_headers(secret, no_transcript, key=_new_key()),
            422,
        ),
        Delivery(
            "oversized body",
            path,
            oversized,
            signed_headers(secret, oversized, key=_new_key()),
            413,
        ),
    ]
    return deliveries


def _post(client: httpx.Client, d: Delivery) -> tuple[int, dict[str, Any]]:
    response = client.post(d.path, content=d.body, headers=d.headers)
    try:
        data = response.json()
    except ValueError:
        data = {}
    return response.status_code, data if isinstance(data, dict) else {"body": data}


@app.command("list")
def list_fixtures(fixtures_dir: FixturesOpt = DEFAULT_FIXTURES) -> None:
    for name, payload in load_fixtures(fixtures_dir).items():
        typer.echo(f"{name:40} {payload['event_type']}")


@app.command()
def send(
    fixture: str,
    times: Annotated[
        int, typer.Option(help="Send the same delivery N times (N>1 = duplicates).")
    ] = 1,
    key: Annotated[str | None, typer.Option(help="Idempotency key (default: random).")] = None,
    fixtures_dir: FixturesOpt = DEFAULT_FIXTURES,
) -> None:
    settings = get_settings()
    payloads = load_fixtures(fixtures_dir)
    if fixture not in payloads:
        raise typer.BadParameter(f"unknown fixture; choose from: {', '.join(payloads)}")
    path, secret = _secret(settings, payloads[fixture])
    body = json.dumps(payloads[fixture]).encode()
    key = key or _new_key()
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        for i in range(1, times + 1):
            d = Delivery(fixture, path, body, signed_headers(secret, body, key=key), 202)
            status, data = _post(client, d)
            typer.echo(f"#{i} {status} {json.dumps(data)}")


@app.command()
def scenarios(fixtures_dir: FixturesOpt = DEFAULT_FIXTURES) -> None:
    settings = get_settings()
    deliveries = build_scenarios(settings, load_fixtures(fixtures_dir))
    failures = 0
    with httpx.Client(base_url=settings.api_base_url, timeout=10) as client:
        typer.echo(f"{'scenario':48} {'expect':>6} {'got':>4}  result")
        for d in deliveries:
            status, data = _post(client, d)
            ok = status == d.expect_status and (
                d.expect_duplicate is None or data.get("duplicate") == d.expect_duplicate
            )
            failures += not ok
            note = (
                f"duplicate={data['duplicate']}" if "duplicate" in data else data.get("detail", "")
            )
            if isinstance(note, list):
                note = "; ".join(f"{e.get('loc')}: {e.get('msg')}" for e in note[:2])
            typer.echo(
                f"{d.name:48} {d.expect_status:>6} {status:>4}  {'ok ' if ok else 'BAD'} {note}"
            )
    typer.echo(f"\n{len(deliveries) - failures}/{len(deliveries)} behaved as expected")
    raise typer.Exit(code=1 if failures else 0)
