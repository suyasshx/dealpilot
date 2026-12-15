"""How documents look outside the database: the .eml file and the Slack message."""

import email
import uuid
from email import policy
from typing import Any

import pytest

from dealpilot.db.models import Deal, Document
from dealpilot.documents.content import EmailContent, Person
from dealpilot.documents.export import to_eml
from dealpilot.slack.documents import APPROVE, EDIT, REJECT, document_blocks, edit_modal
from tests.unit.test_proposal_pdf import proposal

CONTENT = EmailContent(
    sender=Person(name="Jonas Weber", email="jonas.weber@complyco.example"),
    to=(
        Person(name="Katrin Vogel", email="k.vogel@brandt-spedition.example"),
        Person(name="", email="info@brandt-spedition.example"),
    ),
    subject="Your path to ISO 27001",
    body="Hi Katrin,\n\nthank you for the call. Grüße & <3",
    facts={"Call": "1 December 2026"},
)
DEAL = Deal(id=uuid.UUID(int=1), name="Brandt - ISO27001")


def document(kind: str, content: dict[str, Any], **fields: Any) -> Document:
    values = {"id": uuid.UUID(int=2), "kind": kind, "version": 1, "status": "draft", **fields}
    return Document(content=content, **values)


def buttons(blocks: list[dict[str, Any]]) -> list[str]:
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def test_the_exported_email_opens_as_an_unsent_draft() -> None:
    message = email.message_from_bytes(to_eml(CONTENT), policy=policy.default)
    assert message["From"] == "Jonas Weber <jonas.weber@complyco.example>"
    assert message["To"] == (
        "Katrin Vogel <k.vogel@brandt-spedition.example>, info@brandt-spedition.example"
    )
    assert (message["Subject"], message["X-Unsent"]) == (CONTENT.subject, "1")
    assert message.get_content().replace("\r\n", "\n").strip() == CONTENT.body


def test_an_address_with_an_accent_can_be_exported() -> None:
    rene = Person(name="René", email="rené@brandt-spedition.example")
    exported = to_eml(CONTENT.model_copy(update={"to": (rene,)}))
    assert "rené@brandt-spedition.example" in exported.decode("utf-8")


def test_a_line_break_in_a_name_is_removed() -> None:
    katrin = Person(name=" Katrin\r\nVogel ", email="k.vogel@brandt-spedition.example")
    assert katrin.name == "Katrin Vogel"
    to_eml(CONTENT.model_copy(update={"to": (katrin,)}))  # would raise ValueError


def test_a_subject_cannot_add_recipients() -> None:
    sneaky = CONTENT.model_copy(update={"subject": "Hello\nBcc: everyone@example.com"})
    with pytest.raises(ValueError, match=r"linefeed|newline|carriage"):
        to_eml(sneaky)


def test_an_email_can_be_approved_edited_or_rejected_in_slack() -> None:
    drafted = document("follow_up_email", CONTENT.model_dump(mode="json"), model="qwen3:4b")
    blocks = document_blocks(drafted, DEAL)
    assert buttons(blocks) == [APPROVE, EDIT, REJECT]
    text = str(blocks)
    assert "Written by qwen3:4b" in text
    assert "Grüße &amp; &lt;3" in text  # escaped for Slack
    values = [b["element"]["initial_value"] for b in edit_modal(drafted)["blocks"]]
    assert values == [CONTENT.subject, CONTENT.body]


def test_a_proposal_shows_its_price_and_who_may_approve_it() -> None:
    content = proposal(include_audit=True, discount_percent=15).model_dump(mode="json")
    blocks = document_blocks(document("proposal", content), DEAL)
    text = str(blocks)
    assert buttons(blocks) == [APPROVE, REJECT]  # prices are changed by drafting a new one
    assert "ISO 27001 subscription: €12,000.00 a year" in text
    assert "Total: €24,700.00" in text
    assert "The 15% discount needs an admin's approval" in text


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("approved", "Approved by <@U1>"),
        ("rejected", "Rejected by <@U1>"),
        ("superseded", "Out of date"),
    ],
)
def test_a_decided_document_has_no_buttons(status: str, expected: str) -> None:
    email_blocks = document_blocks(
        document(
            "follow_up_email", CONTENT.model_dump(mode="json"), status=status, decided_by="U1"
        ),
        DEAL,
    )
    assert buttons(email_blocks) == []
    assert expected in str(email_blocks)
    content = proposal().model_dump(mode="json")
    blocks = document_blocks(document("proposal", content, status=status, decided_by="U1"), DEAL)
    assert buttons(blocks) == []
    assert expected in str(blocks)
