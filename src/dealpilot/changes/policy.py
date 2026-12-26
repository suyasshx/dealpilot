"""Risk and auto-apply policy for a proposed change.

high risk (always a human):
  - fields marked always_review (stage, budget, deadline, next step date, economic buyer,
    champion), or
  - replacing a value that is already there.
low risk:
  - filling an empty field, or adding items to a set.
Auto-apply (if enabled): low risk AND confidence >= the configured threshold. Everything
else waits for a person in Slack.
"""

from dataclasses import dataclass
from typing import Literal

from dealpilot.changes.diff import FieldChange
from dealpilot.changes.fields import FIELDS

POLICY_ID = "policy:auto_apply_v1"  # recorded as the approver of auto-applied changes


@dataclass(frozen=True)
class Assessment:
    risk: Literal["low", "high"]
    auto_apply: bool
    reason: str


def assess(change: FieldChange, *, auto_apply_enabled: bool, min_confidence: float) -> Assessment:
    spec = FIELDS[change.field]
    if spec.always_review:
        return Assessment("high", False, f"{spec.label} always needs review")
    replacing = spec.kind != "set" and change.old not in (None, "")
    if replacing:
        return Assessment("high", False, "replaces an existing value")
    if not auto_apply_enabled:
        return Assessment("low", False, "auto-apply disabled")
    if change.confidence < min_confidence:
        return Assessment("low", False, f"confidence {change.confidence:.2f} < {min_confidence}")
    return Assessment("low", True, "fills an empty field / adds to a set with high confidence")
