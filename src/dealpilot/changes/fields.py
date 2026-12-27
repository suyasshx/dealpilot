"""The field registry: every deal field DealPilot changes and keeps in sync.

One place defines, per field: its label, how its value is represented in JSON (proposals,
audit log, outbox, Slack), how a human edit is parsed, and whether a change always needs a
human. Diffing, policy, Slack rendering and (in M4) HubSpot mapping all read from here, so
adding a field is one entry, not five edits.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from dealpilot.core.money import euros
from dealpilot.core.text import can_be_stored
from dealpilot.db.models import DEAL_STAGES, FRAMEWORKS

Kind = Literal["text", "date", "int", "money", "set", "stage"]
Json = Any  # a JSON-serializable value: str, int, list[str] or None

FRAMEWORK_LABELS = {"iso27001": "ISO 27001", "soc2": "SOC 2", "tisax": "TISAX", "gdpr": "GDPR"}
MAX_EUROS = 1_000_000_000  # the budget columns hold about twice that
MAX_TYPED = 3_000  # characters: what an input in Slack can hold, so it is the same everywhere


@dataclass(frozen=True)
class FieldSpec:
    name: str  # deals column
    label: str
    kind: Kind
    # Always needs a human, whatever the confidence: the fields a forecast or a
    # relationship depends on, and dates, which a model gets wrong as confidently as
    # right (ADR-010).
    always_review: bool = False
    allowed: tuple[str, ...] = ()  # for sets of fixed values (frameworks)

    def to_json(self, column_value: Any) -> Json:
        if column_value is None:
            return [] if self.kind == "set" else None
        if self.kind == "date":
            return column_value.isoformat()
        if self.kind == "set":
            return sorted(column_value)
        return column_value

    def from_json(self, value: Json) -> Any:
        if value is None:
            return [] if self.kind == "set" else None
        if self.kind == "date":
            return date.fromisoformat(value)
        if self.kind == "set":
            return sorted(value)
        return value

    def parse_input(self, text: str) -> Json:
        """Parse what a rep typed, in Slack or on the web. Raises ValueError with a message
        meant for the rep."""
        text = text.strip()
        if not can_be_stored(text):
            raise ValueError("This contains a character that isn't text. Type it again.")
        if not text and self.kind != "stage":  # a deal always has a stage
            return [] if self.kind == "set" else None
        if len(text) > MAX_TYPED:
            raise ValueError(f"Use at most {MAX_TYPED:,} characters.")
        if self.kind == "date":
            try:
                return date.fromisoformat(text).isoformat()
            except ValueError:
                raise ValueError("Use a date like 2027-03-31.") from None
        if self.kind == "int":
            digits = text.replace(",", "").replace(".", "").replace(" ", "").removesuffix("€")
            if not digits.isdigit():
                raise ValueError("Use a whole number of euros, like 25000.")
            if len(digits) > 10 or int(digits) > MAX_EUROS:
                raise ValueError(f"Use at most {MAX_EUROS:,} euros.")
            return int(digits)
        if self.kind == "money":
            raise ValueError("The amount comes from an approved proposal.")
        if self.kind == "set":
            items = sorted({part.strip() for part in text.split(",") if part.strip()})
            if self.allowed and (unknown := set(items) - set(self.allowed)):
                raise ValueError(f"Unknown: {', '.join(sorted(unknown))}. Allowed: "
                                 f"{', '.join(self.allowed)}.")  # fmt: skip
            return items
        if self.kind == "stage":
            if text not in DEAL_STAGES:
                raise ValueError(f"Use one of: {', '.join(DEAL_STAGES)}.")
            return text
        return text

    @property
    def hint(self) -> str:
        """What parse_input() takes, for the person typing."""
        if self.kind == "date":
            return "A date like 2027-03-31."
        if self.kind == "int":
            return "A whole number of euros, like 25000."
        if self.kind == "set":
            allowed = f" Allowed: {', '.join(self.allowed)}." if self.allowed else ""
            return f"Comma-separated.{allowed}"
        if self.kind == "stage":
            return f"One of: {', '.join(DEAL_STAGES)}."
        return "Plain text."

    def render(self, value: Json) -> str:
        """Human-readable value for Slack and the CLI."""
        if value is None or value == []:
            return "(empty)"
        if self.kind == "set":
            return ", ".join(value)
        if self.kind == "int":
            return f"€{value:,}"
        if self.kind == "money":
            return euros(value)
        return str(value)


FIELDS: dict[str, FieldSpec] = {
    spec.name: spec
    for spec in [
        FieldSpec("stage", "Stage", "stage", always_review=True),
        FieldSpec("frameworks", "Frameworks", "set", allowed=FRAMEWORKS),
        FieldSpec("compelling_event", "Compelling event", "text"),
        FieldSpec("compelling_event_date", "Deadline", "date", always_review=True),
        FieldSpec("budget_min_eur", "Budget (min)", "int", always_review=True),
        FieldSpec("budget_max_eur", "Budget (max)", "int", always_review=True),
        FieldSpec("next_step", "Next step", "text"),
        FieldSpec("next_step_date", "Next step date", "date", always_review=True),
        FieldSpec("competitors", "Competitors", "set"),
        FieldSpec("metrics", "Metrics", "text"),
        FieldSpec("economic_buyer", "Economic buyer", "text", always_review=True),
        FieldSpec("decision_criteria", "Decision criteria", "text"),
        FieldSpec("decision_process", "Decision process", "text"),
        FieldSpec("paper_process", "Paper process", "text"),
        FieldSpec("identified_pain", "Identified pain", "text"),
        FieldSpec("champion", "Champion", "text", always_review=True),
        # Set by approving a proposal (documents/service.py). No extraction can propose it.
        FieldSpec("amount_cents", "Amount", "money", always_review=True),
    ]
}
