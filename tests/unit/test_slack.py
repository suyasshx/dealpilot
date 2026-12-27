import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx

from dealpilot.changes.policy import POLICY_ID
from dealpilot.db.models import (
    Approval,
    Deal,
    Document,
    Extraction,
    Interaction,
    ProposedChange,
)
from dealpilot.slack.blocks import edit_modal, escape, review_blocks
from dealpilot.slack.client import HttpSlackClient, SlackError, build_slack_client
from dealpilot.slack.documents import document_blocks
from dealpilot.slack.signatures import SlackSignatureError, sign, verify
from tests.conftest import make_settings

# --- signatures --------------------------------------------------------------------------

SECRET = "8f742231b10e8888abcd99yyyzzz85a5"
BODY = b"payload=%7B%22type%22%3A%22block_actions%22%7D"
NOW = 1_800_000_000


def check(**overrides: object) -> None:
    args: dict[str, object] = {
        "secret": SECRET,
        "timestamp_header": str(NOW),
        "signature_header": sign(SECRET, NOW, BODY),
        "body": BODY,
        "now": NOW,
        "tolerance_seconds": 300,
    }
    verify(**(args | overrides))  # type: ignore[arg-type]


def test_slack_signature_format() -> None:
    # Slack's documented scheme: "v0=" + hex HMAC-SHA256 over "v0:{ts}:{body}".
    import hashlib
    import hmac

    expected = hmac.new(SECRET.encode(), f"v0:{NOW}:".encode() + BODY, hashlib.sha256).hexdigest()
    assert sign(SECRET, NOW, BODY) == f"v0={expected}"
    check()


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"body": BODY + b"x"}, "mismatch"),
        ({"secret": "other"}, "mismatch"),
        ({"now": NOW + 301}, "tolerance"),
        ({"timestamp_header": None}, "missing"),
        ({"timestamp_header": "soon"}, "malformed"),
        ({"secret": None}, "no Slack signing secret"),
        ({"secret": ""}, "no Slack signing secret"),  # empty secret must not "verify"
    ],
)
def test_bad_slack_requests(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(SlackSignatureError, match=reason):
        check(**overrides)


# --- client --------------------------------------------------------------------------------

API = "https://slack.test/api"


def client() -> HttpSlackClient:
    return HttpSlackClient("xoxb-test", API, http=httpx.AsyncClient())


@respx.mock
async def test_post_message_sends_token_and_returns_channel_and_ts() -> None:
    route = respx.post(f"{API}/chat.postMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "channel": "D123", "ts": "1.2"})
    )
    assert await client().post_message("U1", "hi", [{"type": "divider"}]) == ("D123", "1.2")
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer xoxb-test"


@respx.mock
async def test_slack_errors_arrive_as_http_200() -> None:
    respx.post(f"{API}/chat.update").mock(
        return_value=httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
    )
    with pytest.raises(SlackError) as caught:
        await client().update_message("C1", "1.2", "x", [])
    assert caught.value.permanent


@respx.mock
async def test_rate_limit_is_transient_with_retry_after() -> None:
    respx.post(f"{API}/views.open").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "7"})
    )
    with pytest.raises(SlackError) as caught:
        await client().open_view("trigger", {})
    assert caught.value.retry_after == 7
    assert not caught.value.permanent


async def test_respond_only_posts_to_slack() -> None:
    with pytest.raises(SlackError, match=r"hooks\.slack\.com"):
        await client().respond("http://169.254.169.254/latest/meta-data", "hi")


def test_no_token_means_no_client() -> None:
    assert build_slack_client(make_settings()) is None
    assert build_slack_client(make_settings(slack_bot_token="xoxb-1")) is not None


# --- blocks --------------------------------------------------------------------------------


def test_escape_stops_mentions_and_links() -> None:
    assert (
        escape("<!channel> & <http://x|click>") == "&lt;!channel&gt; &amp; &lt;http://x|click&gt;"
    )


def _review(status: str, approval: Approval | None) -> list[dict[str, Any]]:
    deal = Deal(id=uuid.uuid4(), name="Brandt - ISO", account_id=uuid.uuid4())
    interaction = Interaction(
        kind="call", title="Intro <x>", occurred_at=datetime(2026, 12, 1, tzinfo=UTC)
    )
    extraction = Extraction(id=uuid.uuid4(), model="qwen3:4b")
    change = ProposedChange(
        id=uuid.uuid4(),
        field="budget_max_eur",
        old_value=None,
        new_value=30000,
        evidence_quote="we earmarked <!channel> thirty thousand",
        confidence=Decimal("0.7"),
        risk="high",
        status=status,
    )
    return review_blocks(deal, interaction, extraction, [(change, approval)])


def test_pending_change_has_buttons_and_escaped_evidence() -> None:
    blocks = _review("pending", None)
    text = str(blocks)
    assert "&lt;!channel&gt;" in text
    assert "<!channel>" not in text
    assert "Intro &lt;x&gt;" in text
    assert "€30,000" in text
    [actions] = [b for b in blocks if b["type"] == "actions"]
    assert [e["action_id"] for e in actions["elements"]] == ["approve", "edit", "reject"]


def test_decided_change_shows_outcome_instead_of_buttons() -> None:
    by_policy = Approval(decision="approve", actor_id=POLICY_ID, final_value=30000)
    assert "automatically" in str(_review("approved", by_policy))
    by_rep = Approval(decision="reject", actor_id="UJONAS", final_value=None)
    blocks = _review("rejected", by_rep)
    assert "Rejected by <@UJONAS>" in str(blocks)
    assert not [b for b in blocks if b["type"] == "actions"]


def test_who_decided_on_the_web_is_not_a_slack_mention() -> None:
    jonas = "jonas.weber@complyco.example"
    by_jonas = Approval(decision="edit", actor_id=jonas, final_value=28000)
    assert f"Edited and applied by {jonas}: €28,000" in str(_review("approved", by_jonas))
    by_jonas = Approval(decision="reject", actor_id=jonas, final_value=None)
    assert f"Rejected by {jonas}" in str(_review("rejected", by_jonas))
    deal = Deal(name="Brandt - ISO")
    for by, shown in ((jonas, jonas), ("UJONAS", "<@UJONAS>")):
        email = Document(
            kind="follow_up_email",
            status="approved",
            decided_by=by,
            content={
                "sender": {"name": "Jonas Weber", "email": jonas},
                "to": [],
                "subject": "Hello",
                "body": "Hi",
                "facts": {},
            },
        )
        assert f"Approved by {shown}" in str(document_blocks(email, deal))


def test_edit_modal_carries_the_change_id_and_current_value() -> None:
    change = ProposedChange(
        id=uuid.uuid4(),
        field="frameworks",
        new_value=["iso27001", "tisax"],
        evidence_quote="they want TISAX too",
    )
    modal = edit_modal(change)
    assert modal["private_metadata"] == str(change.id)
    element = modal["blocks"][1]["element"]
    assert element["initial_value"] == "iso27001, tisax"
