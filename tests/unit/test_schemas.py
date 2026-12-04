import json

import pytest
from pydantic import ValidationError

from dealpilot.ingestion.processing import account_name_from_domain, prospect_domain
from dealpilot.ingestion.schemas import (
    CallCompleted,
    EmailMessage,
    Participant,
    call_to_draft,
    email_to_draft,
)
from tests.conftest import FIXTURES_DIR


def load(name: str) -> bytes:
    return (FIXTURES_DIR / f"{name}.json").read_bytes()


def test_all_fixtures_validate() -> None:
    for path in FIXTURES_DIR.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        model = CallCompleted if payload["event_type"] == "call.completed" else EmailMessage
        model.model_validate(payload)


def test_call_renders_speaker_lines() -> None:
    draft = call_to_draft(CallCompleted.model_validate_json(load("brandt_discovery_call")))
    lines = draft.content.splitlines()
    assert lines[0].startswith("Jonas Weber: Morning Katrin")
    assert draft.kind == "call"
    assert draft.source_ref == "rec_7f3a91c2"
    assert len(lines) == 22


def test_email_renders_headers_and_dedupes_participants() -> None:
    draft = email_to_draft(EmailMessage.model_validate_json(load("brandt_pricing_email")))
    assert draft.content.startswith("From: Katrin Vogel <k.vogel@brandt-spedition.example>")
    assert "Subject: Re: ISO 27001 – next steps" in draft.content  # noqa: RUF001 (fixture text)
    assert [p.email for p in draft.participants] == [
        "k.vogel@brandt-spedition.example",
        "jonas.weber@complyco.example",
        "m.lenz@brandt-spedition.example",
    ]


def test_emails_are_normalized_and_validated() -> None:
    payload = json.loads(load("lumen_soc2_discovery_call"))
    payload["participants"][1]["email"] = "  Priya@LumenHealth.EXAMPLE "
    call = CallCompleted.model_validate(payload)
    assert call.participants[1].email == "priya@lumenhealth.example"

    payload["participants"][1]["email"] = "not-an-email"
    with pytest.raises(ValidationError):
        CallCompleted.model_validate(payload)


def test_unknown_fields_are_ignored_but_required_ones_enforced() -> None:
    payload = json.loads(load("lumen_soc2_discovery_call"))
    CallCompleted.model_validate({**payload, "recorder_version": "9.1"})
    with pytest.raises(ValidationError):
        CallCompleted.model_validate({**payload, "transcript": []})
    with pytest.raises(ValidationError):  # naive datetime: we require a timezone
        CallCompleted.model_validate({**payload, "started_at": "2026-12-03T16:30:00"})


def test_prospect_domain_ignores_internal_and_picks_most_common() -> None:
    people = (
        Participant("Rep", "rep@complyco.example"),
        Participant("A", "a@consultant.example"),
        Participant("B", "b@prospect.example"),
        Participant("C", "c@prospect.example"),
    )
    assert prospect_domain(people, ["complyco.example"]) == "prospect.example"
    assert prospect_domain(people[:1], ["complyco.example"]) is None


def test_prospect_domain_tie_is_first_seen() -> None:
    people = (Participant(None, "x@first.example"), Participant(None, "y@second.example"))
    assert prospect_domain(people, []) == "first.example"


def test_account_name_from_domain() -> None:
    assert account_name_from_domain("brandt-spedition.example") == "Brandt Spedition"
