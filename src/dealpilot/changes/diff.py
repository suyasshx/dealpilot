"""Diff an extraction against the current deal: field-level changes, each with evidence.

Pure functions, no database: (current deal values, DealInsights) -> list of changes.

Rules:
- Only facts that survived the evidence check are here at all (the extraction stored them).
- Single-value fields: propose when the extracted value differs from the current one
  (text compared case- and whitespace-insensitively, so rewording alone is not a change).
- Sets (frameworks, competitors): only ever ADD items. A call that doesn't mention a
  competitor is not evidence that the competitor left.
- Stage: only forward. A conversation that sounds like "discovery" doesn't move a deal
  back from "proposal"; closed deals are never moved.
"""

from dataclasses import dataclass
from datetime import date

from dealpilot.agents.schema import DealInsights
from dealpilot.changes.fields import FIELDS, Json
from dealpilot.db.models import DEAL_STAGES, OPEN_DEAL_STAGES


@dataclass(frozen=True)
class Candidate:
    """One fact from the extraction, as a value for one deal field."""

    field: str
    value: Json
    quote: str
    confidence: float


@dataclass(frozen=True)
class FieldChange:
    field: str
    old: Json
    new: Json
    quote: str
    confidence: float


def candidates(insights: DealInsights) -> list[Candidate]:
    out: list[Candidate] = []

    def add(field: str, value: Json, quote: str, confidence: float) -> None:
        if value is not None:
            out.append(Candidate(field, value, quote, confidence))

    for fw in insights.frameworks:
        add("frameworks", fw.value, fw.quote, fw.confidence)
    for comp in insights.competitors:
        add("competitors", comp.value.strip(), comp.quote, comp.confidence)

    if (ev := insights.compelling_event) is not None:
        add("compelling_event", ev.value.description, ev.quote, ev.confidence)
        deadline = ev.value.deadline.isoformat() if ev.value.deadline else None
        add("compelling_event_date", deadline, ev.quote, ev.confidence)

    if (budget := insights.budget) is not None:
        add("budget_min_eur", budget.value.min_eur, budget.quote, budget.confidence)
        add("budget_max_eur", budget.value.max_eur, budget.quote, budget.confidence)

    if insights.next_steps:
        # The CRM holds ONE next step: the soonest dated one, else the first mentioned.
        dated = [s for s in insights.next_steps if s.value.due_date is not None]
        step = (
            min(dated, key=lambda s: s.value.due_date or date.max)
            if dated
            else insights.next_steps[0]
        )
        add("next_step", step.value.action, step.quote, step.confidence)
        due = step.value.due_date.isoformat() if step.value.due_date else None
        add("next_step_date", due, step.quote, step.confidence)

    for name, fact in insights.meddpicc.model_dump().items():
        if fact is not None:
            add(name, fact["value"], fact["quote"], fact["confidence"])

    if (stage := insights.stage_suggestion) is not None:
        add("stage", stage.value.stage, stage.quote, stage.confidence)
    return out


def _same(a: Json, b: Json) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.lower().split()) == " ".join(b.lower().split())
    return bool(a == b)


def diff(current: dict[str, Json], insights: DealInsights) -> list[FieldChange]:
    """current: deal values in their JSON form (FieldSpec.to_json), keyed by field."""
    changes: list[FieldChange] = []
    by_field: dict[str, list[Candidate]] = {}
    for c in candidates(insights):
        by_field.setdefault(c.field, []).append(c)

    for field, cands in by_field.items():
        spec = FIELDS[field]
        old = current.get(field)

        if spec.kind == "set":
            have = {v.lower() for v in old or []}
            added: dict[str, Candidate] = {}
            for c in sorted(cands, key=lambda c: -c.confidence):
                if c.value.lower() not in have and c.value.lower() not in added:
                    added[c.value.lower()] = c
            if added:
                new = sorted({*(old or []), *(c.value for c in added.values())})
                best = next(iter(added.values()))
                changes.append(FieldChange(field, old or [], new, best.quote,
                                           min(c.confidence for c in added.values())))  # fmt: skip
            continue

        c = max(cands, key=lambda c: c.confidence)
        if spec.kind == "stage":
            if old not in OPEN_DEAL_STAGES:
                continue  # closed deals are not moved by a conversation
            if DEAL_STAGES.index(c.value) <= DEAL_STAGES.index(old):
                continue  # forward only
        if not _same(c.value, old):
            changes.append(FieldChange(field, old, c.value, c.quote, c.confidence))

    order = list(FIELDS)
    return sorted(changes, key=lambda ch: order.index(ch.field))
