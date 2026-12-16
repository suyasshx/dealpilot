"""Deal and company fields <-> HubSpot properties. The one module that knows both sides.

HubSpot's API takes every property value as a string, and "" clears a property. Reading
back uses the same rules, so a value survives the round trip:
    to_hubspot(field, json_value) -> str      from_hubspot(field, str) -> json_value
(json_value is the field's JSON form from changes/fields.py: what proposals, the audit log
and the outbox hold.)

How each kind is written:
- text   as is
- int    "25000"
- date   "2027-06-30" (HubSpot date properties take an ISO date, meaning midnight UTC)
- set    the whole set, sorted. Frameworks is a multiple-checkbox property: "gdpr;iso27001".
         No leading ";": that would ADD to the options HubSpot already holds instead of
         replacing them. Competitors are free text (names can't be checkbox options), so
         they go in a text property: "Certivo; Vanta".
- stage  a stage id of HubSpot's default pipeline, by position (STAGE_IDS)
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from dealpilot.changes.fields import FIELDS, FRAMEWORK_LABELS, Json
from dealpilot.db.models import FRAMEWORKS, Account, Deal

GROUP = "dealpilot"  # property group for our custom properties, on deals and companies
GROUP_LABEL = "DealPilot"

# Unique-value properties: the upsert keys that make creating a record idempotent.
DEAL_ID_PROPERTY = "dealpilot_deal_id"
ACCOUNT_ID_PROPERTY = "dealpilot_account_id"

PIPELINE = "default"
# Our stages onto the default pipeline's stages, by position, so "forward" means the same on
# both sides. HubSpot's labels differ ("demo" shows as "Qualified to buy"); they can be
# renamed in HubSpot's settings without changing these ids. `dealpilot hubspot setup`
# checks that the portal has them.
STAGE_IDS: dict[str, str] = {
    "discovery": "appointmentscheduled",
    "demo": "qualifiedtobuy",
    "evaluation": "presentationscheduled",
    "proposal": "decisionmakerboughtin",
    "negotiation": "contractsent",
    "closed_won": "closedwon",
    "closed_lost": "closedlost",
}
STAGES_BY_ID = {hubspot: ours for ours, hubspot in STAGE_IDS.items()}


@dataclass(frozen=True)
class PropertyDef:
    """A custom HubSpot property that `dealpilot hubspot setup` creates."""

    name: str
    label: str
    type: str  # HubSpot's data type: string, number, date, enumeration
    field_type: str  # how HubSpot shows it: text, textarea, number, date, checkbox
    options: tuple[tuple[str, str], ...] = ()  # (value, label), for enumerations
    unique: bool = False  # hasUniqueValue: can be used as an upsert key

    def body(self) -> dict[str, Any]:
        """The request body for creating it (Properties API)."""
        body: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "fieldType": self.field_type,
            "groupName": GROUP,
            "description": "Maintained by DealPilot.",
            "hasUniqueValue": self.unique,
        }
        if self.options:
            body["options"] = [
                {"label": label, "value": value, "displayOrder": i, "hidden": False}
                for i, (value, label) in enumerate(self.options)
            ]
        return body


@dataclass(frozen=True)
class FieldMapping:
    field: str  # key in changes/fields.py FIELDS, and the deals column
    property: str  # HubSpot internal property name
    custom: PropertyDef | None = None  # None: a standard HubSpot property
    separator: str = ";"  # sets only


def _custom(
    name: str, label: str, type_: str, field_type: str, *, separator: str = ";"
) -> FieldMapping:
    prop = f"dealpilot_{name}"
    return FieldMapping(name, prop, PropertyDef(prop, label, type_, field_type), separator)


# Every field in the registry, and only those: they are what DealPilot writes after an
# approval and what it reads back from HubSpot webhooks.
DEAL_FIELDS: dict[str, FieldMapping] = {
    m.field: m
    for m in [
        FieldMapping("stage", "dealstage"),
        FieldMapping(
            "frameworks",
            "dealpilot_frameworks",
            PropertyDef(
                "dealpilot_frameworks",
                "Frameworks",
                "enumeration",
                "checkbox",
                options=tuple((f, FRAMEWORK_LABELS[f]) for f in FRAMEWORKS),
            ),
        ),
        _custom("compelling_event", "Compelling event", "string", "textarea"),
        _custom("compelling_event_date", "Compelling event deadline", "date", "date"),
        _custom("budget_min_eur", "Budget min (EUR)", "number", "number"),
        _custom("budget_max_eur", "Budget max (EUR)", "number", "number"),
        FieldMapping("next_step", "hs_next_step"),
        _custom("next_step_date", "Next step date", "date", "date"),
        _custom("competitors", "Competitors", "string", "textarea", separator="; "),
        _custom("metrics", "Metrics", "string", "textarea"),
        _custom("economic_buyer", "Economic buyer", "string", "textarea"),
        _custom("decision_criteria", "Decision criteria", "string", "textarea"),
        _custom("decision_process", "Decision process", "string", "textarea"),
        _custom("paper_process", "Paper process", "string", "textarea"),
        _custom("identified_pain", "Identified pain", "string", "textarea"),
        _custom("champion", "Champion", "string", "textarea"),
        FieldMapping("amount_cents", "amount"),  # HubSpot holds it in euros: "26500.00"
    ]
}
FIELD_BY_PROPERTY: dict[str, str] = {m.property: m.field for m in DEAL_FIELDS.values()}

DEAL_PROPERTY_DEFS: list[PropertyDef] = [
    PropertyDef(DEAL_ID_PROPERTY, "DealPilot deal ID", "string", "text", unique=True),
    *(m.custom for m in DEAL_FIELDS.values() if m.custom is not None),
]
COMPANY_PROPERTY_DEFS: list[PropertyDef] = [
    PropertyDef(ACCOUNT_ID_PROPERTY, "DealPilot account ID", "string", "text", unique=True),
]
# Standard properties we write; setup checks the portal has them.
STANDARD_DEAL_PROPERTIES = ("dealname", "pipeline", "dealstage", "amount", "hs_next_step")
STANDARD_COMPANY_PROPERTIES = ("name", "domain", "country", "numberofemployees")


def _item(value: Json) -> str:
    """One element of a set as HubSpot holds it. A ";" inside a name would split it in two on
    the way back."""
    return str(value).replace(";", ",").strip()


def to_hubspot(field: str, value: Json) -> str:
    """A field's JSON value as the string HubSpot stores. "" clears the property."""
    kind = FIELDS[field].kind
    if value is None or value == []:
        return ""
    if kind == "stage":
        return STAGE_IDS[value]
    if kind == "set":
        return DEAL_FIELDS[field].separator.join(sorted(_item(v) for v in value))
    if kind == "int":
        return str(int(value))
    if kind == "money":
        return f"{value // 100}.{value % 100:02d}"
    return str(value)  # text, and dates already in ISO form


def from_hubspot(field: str, raw: str | None) -> Json:
    """A HubSpot value as the field's JSON value.

    Raises ValueError for a value DealPilot can't hold (an unknown framework option, a stage
    of another pipeline, a fractional budget): such a value is reported, never stored.
    """
    spec = FIELDS[field]
    if raw is None or not raw.strip():
        return [] if spec.kind == "set" else None
    if spec.kind == "stage":
        if raw not in STAGES_BY_ID:
            raise ValueError(f"stage {raw!r} is not one of the default pipeline's stages")
        return STAGES_BY_ID[raw]
    if spec.kind == "set":
        items = sorted({part.strip() for part in raw.split(";") if part.strip()})
        if spec.allowed and (unknown := set(items) - set(spec.allowed)):
            raise ValueError(f"unknown {field}: {', '.join(sorted(unknown))}")
        return items
    if spec.kind in ("int", "money"):
        try:
            number = Decimal(raw.strip()) * (100 if spec.kind == "money" else 1)
        except InvalidOperation:
            raise ValueError(f"{field}: {raw!r} is not a number") from None
        if number != number.to_integral_value() or number < 0:
            unit = "cents" if spec.kind == "money" else "euros"
            raise ValueError(f"{field}: {raw!r} is not a whole, non-negative number of {unit}")
        return int(number)
    if spec.kind == "date":
        return _parse_date(raw.strip()).isoformat()
    return raw


def _parse_date(raw: str) -> date:
    """HubSpot returns date properties as "YYYY-MM-DD"; also accept an ISO date-time or epoch
    milliseconds, both at midnight UTC."""
    if raw.isdigit():
        moment = datetime.fromtimestamp(int(raw) / 1000, tz=UTC)
    else:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            raise ValueError(f"{raw!r} is not a date") from None
    if moment.time() != datetime.min.time():
        raise ValueError(f"{raw!r} is not at midnight UTC")
    return moment.date()


def same(field: str, a: Json, b: Json) -> bool:
    """Equal as far as sync is concerned: text ignores whitespace differences, an empty set
    equals None, and a name in a set equals the form HubSpot holds it in."""
    kind = FIELDS[field].kind
    if kind == "set":
        return {_item(v) for v in a or []} == {_item(v) for v in b or []}
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.split()) == " ".join(b.split())
    return bool(a == b)


def deal_properties(deal: Deal, as_of: Mapping[str, Json] | None = None) -> dict[str, str]:
    """Everything we send when creating the deal in HubSpot: identity, name, pipeline and
    every mapped field that has a value.

    as_of overrides fields with the value they had before changes still waiting in the outbox
    (hubspot/sync.py), so those changes then apply on top, in order.
    """
    props = {DEAL_ID_PROPERTY: str(deal.id), "dealname": deal.name, "pipeline": PIPELINE}
    as_of = as_of or {}
    for name, mapping in DEAL_FIELDS.items():
        current = as_of[name] if name in as_of else FIELDS[name].to_json(getattr(deal, name))
        value = to_hubspot(name, current)
        if value:
            props[mapping.property] = value
    return props


def company_properties(account: Account) -> dict[str, str]:
    props = {ACCOUNT_ID_PROPERTY: str(account.id), "name": account.name}
    if account.domain:
        props["domain"] = account.domain
    if account.country:
        props["country"] = account.country
    if account.employee_count is not None:
        props["numberofemployees"] = str(account.employee_count)
    return props
