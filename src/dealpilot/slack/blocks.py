"""Block Kit for the review message and the edit modal.

One message per extraction. Each proposed change shows old -> new, the evidence quote and
the confidence, with Approve / Edit / Reject while it is pending, and its outcome after.
The message is re-rendered from the database after every decision, so it is always the
current state (no state is kept in Slack).
"""

from typing import Any

from dealpilot.changes.fields import FIELDS, Json
from dealpilot.changes.policy import POLICY_ID
from dealpilot.db.models import (
    DEAL_STAGES,
    Approval,
    Deal,
    Extraction,
    Interaction,
    ProposedChange,
)

EDIT_CALLBACK = "edit_change"
EDIT_BLOCK = "value"
EDIT_ACTION = "input"
MAX_QUOTE = 280


def escape(text: str) -> str:
    """Slack mrkdwn treats &, < and > as control characters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def person(actor_id: str) -> str:
    """Slack users decide under their Slack id, people on the web under their email address."""
    return escape(actor_id) if "@" in actor_id else f"<@{actor_id}>"


def _value(field: str, value: Json) -> str:
    return escape(FIELDS[field].render(value))


def _outcome(change: ProposedChange, approval: Approval | None) -> str:
    if change.status == "approved" and approval is not None:
        who = (
            "automatically (low risk, high confidence)"
            if approval.actor_id == POLICY_ID
            else f"by {person(approval.actor_id)}"
        )
        verb = "Edited and applied" if approval.decision == "edit" else "Applied"
        final = (
            f": {_value(change.field, approval.final_value)}" if approval.decision == "edit" else ""
        )
        return f":white_check_mark: {verb} {who}{final}"
    if change.status == "rejected" and approval is not None:
        return f":x: Rejected by {person(approval.actor_id)}"
    if change.status == "conflict":
        return ":warning: Not applied: the deal changed since this was proposed. Check the CRM."
    if change.status == "superseded":
        return ":arrows_counterclockwise: Replaced by a newer conversation"
    return ""


def review_blocks(
    deal: Deal,
    interaction: Interaction,
    extraction: Extraction,
    changes: list[tuple[ProposedChange, Approval | None]],
) -> list[dict[str, Any]]:
    when = interaction.occurred_at.strftime("%d %b %Y")
    title = escape(interaction.title or "untitled")
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"CRM updates: {deal.name}"[:150]},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"From the {interaction.kind} *{title}* on {when}. "
                    f"Proposed by {escape(extraction.model)}; nothing changes in "
                    "the CRM until it is approved.",
                }
            ],
        },
    ]
    for change, approval in changes:
        spec = FIELDS[change.field]
        quote = change.evidence_quote
        quote = quote if len(quote) <= MAX_QUOTE else quote[: MAX_QUOTE - 1] + "…"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*{spec.label}*: {_value(change.field, change.old_value)} → "
                    f"*{_value(change.field, change.new_value)}*\n"
                    f"> _{escape(quote)}_\n"
                    f"confidence {float(change.confidence):.2f} · {change.risk} risk",
                },
            }
        )
        if change.status == "pending":
            cid = str(change.id)
            blocks.append(
                {
                    "type": "actions",
                    "block_id": f"change:{cid}",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "approve",
                            "value": cid,
                            "style": "primary",
                            "text": {"type": "plain_text", "text": "Approve"},
                        },
                        {
                            "type": "button",
                            "action_id": "edit",
                            "value": cid,
                            "text": {"type": "plain_text", "text": "Edit"},
                        },
                        {
                            "type": "button",
                            "action_id": "reject",
                            "value": cid,
                            "style": "danger",
                            "text": {"type": "plain_text", "text": "Reject"},
                        },
                    ],
                }
            )
        else:
            blocks.append(
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": _outcome(change, approval)}],
                }
            )
    pending = sum(c.status == "pending" for c, _ in changes)
    if pending > 1:
        blocks.append(
            {
                "type": "actions",
                "block_id": f"extraction:{extraction.id}",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "approve_all",
                        "value": str(extraction.id),
                        "style": "primary",
                        "text": {"type": "plain_text", "text": f"Approve all {pending}"},
                    }
                ],
            }
        )
    return blocks


def summary_text(deal: Deal, changes: list[tuple[ProposedChange, Approval | None]]) -> str:
    """Plain-text fallback, used in notifications."""
    pending = sum(c.status == "pending" for c, _ in changes)
    return f"{pending} CRM update(s) to review for {deal.name}"


def edit_modal(change: ProposedChange) -> dict[str, Any]:
    spec = FIELDS[change.field]
    hints = {
        "date": "A date like 2027-03-31.",
        "int": "A whole number of euros, like 25000.",
        "set": "Comma-separated."
        + (f" Allowed: {', '.join(spec.allowed)}." if spec.allowed else ""),
        "stage": "One of: " + ", ".join(DEAL_STAGES) + ".",
        "text": "Plain text.",
    }
    initial = change.new_value
    initial_text = ", ".join(initial) if isinstance(initial, list) else str(initial or "")
    return {
        "type": "modal",
        "callback_id": EDIT_CALLBACK,
        "private_metadata": str(change.id),
        "title": {"type": "plain_text", "text": "Edit CRM update"},
        "submit": {"type": "plain_text", "text": "Apply"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*{spec.label}*\n> _{escape(change.evidence_quote[:MAX_QUOTE])}_",
                },
            },
            {
                "type": "input",
                "block_id": EDIT_BLOCK,
                "label": {"type": "plain_text", "text": spec.label},
                "hint": {"type": "plain_text", "text": hints[spec.kind]},
                "element": {
                    "type": "plain_text_input",
                    "action_id": EDIT_ACTION,
                    "initial_value": initial_text[:3000],
                },
            },
        ],
    }
