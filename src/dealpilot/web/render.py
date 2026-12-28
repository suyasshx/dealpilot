"""From data to HTML: the templates, and how values are written for people."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup, escape

from dealpilot.changes.fields import FIELDS, FRAMEWORK_LABELS, Json
from dealpilot.core.money import euros
from dealpilot.db.models import DEAL_STAGES
from dealpilot.documents.content import MONTHS, day
from dealpilot.web.views import HistoryEntry

FOLDER = Path(__file__).parent

# A page shows what customers said and what a model wrote. Jinja escapes all of it, and if
# something slipped through, this keeps it harmless: the pages have no scripts, so the browser
# may not run any, nor load anything from elsewhere.
POLICY = (
    "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
EMPTY = "empty"


def stage(name: str) -> str:
    """closed_won -> "Closed won"."""
    return name.replace("_", " ").capitalize()


def shown(value: Json, field: str) -> str:
    """A deal field's value the way a person would write it."""
    spec = FIELDS[field]
    if value is None or value == []:
        return EMPTY
    if spec.kind == "date":
        return day(date.fromisoformat(value))
    if spec.kind == "stage":
        return stage(value)
    if field == "frameworks":
        return ", ".join(FRAMEWORK_LABELS[f] for f in value)
    return spec.render(value)


def _day(when: date | str) -> str:
    """Documents keep their dates as text (documents/content.py)."""
    return day(date.fromisoformat(when) if isinstance(when, str) else when)


def short_day(when: date) -> str:
    """For a table: "24 Nov 2026"."""
    return f"{when.day} {MONTHS[when.month - 1][:3]} {when.year}"


def moment(at: datetime) -> str:
    at = at.astimezone(UTC)
    return f"{day(at.date())}, {at:%H:%M} UTC"


def commands(text: str) -> Markup:
    """What stands between backticks is a command: "see `dealpilot outbox dead`"."""
    parts = escape(text).split("`")
    code = Markup("<code>{}</code>")
    return Markup("").join(code.format(p) if i % 2 else p for i, p in enumerate(parts))


def told(entry: HistoryEntry) -> str:
    """One entry of a deal's history as a sentence."""
    field = entry.field or ""
    label = FIELDS[field].label if field in FIELDS else field
    document = "follow-up email" if entry.document == "follow_up_email" else "proposal"

    match entry.action:
        case "deal.created":
            return "The deal was created from a conversation."
        case "deal.field_updated" | "crm.edit" | "crm.resynced":
            old, new = shown(entry.old_value, field), shown(entry.new_value, field)
            if new == EMPTY:
                return f"{entry.by} cleared {label}, which was {old}."
            verb, before = ("set", "") if old == EMPTY else ("changed", f" from {old}")
            return f"{entry.by} {verb} {label}{before} to {new}."
        case "crm.write_conflict":
            return f"{label} was not written: somebody had changed it in HubSpot."
        case "change.rejected":
            return f"{entry.by} rejected the change to {label}."
        case "change.conflict":
            return f"The change to {label} was not applied: the deal had changed."
        case "document.drafted":
            return f"{entry.by} drafted a {document}."
        case "document.approved":
            return f"{entry.by} approved the {document}."
        case "document.rejected":
            return f"{entry.by} rejected the {document}."
        case "document.outdated":
            return f"The {document} was out of date and can't be approved any more."
        case _:
            return f"{entry.action}."


_env = Environment(
    loader=FileSystemLoader(FOLDER / "templates"),
    autoescape=True,
    undefined=StrictUndefined,  # a typo in a template is an error, not an empty space
    trim_blocks=True,
    lstrip_blocks=True,
)
_env.filters.update(
    commands=commands,
    day=_day,
    euros=euros,
    moment=moment,
    short_day=short_day,
    shown=shown,
    stage=stage,
    told=told,
)
_env.globals.update(FIELDS=FIELDS, stages=DEAL_STAGES)
_templates = Jinja2Templates(env=_env)


def render(
    request: Request,
    template: str,
    context: Mapping[str, Any],
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    return _templates.TemplateResponse(
        request,
        template,
        # Nobody is logged in, unless the route says so. Only the demo marks its requests.
        {"user": None, "demo": "demo" in request.scope, **context},
        status_code=status_code,
        headers={**(headers or {}), "Content-Security-Policy": POLICY},
    )
