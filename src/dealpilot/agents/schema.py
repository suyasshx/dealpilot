"""DealInsights: what the extraction agent returns.

Rule: every fact is a Cited[T] (value + confidence + verbatim quote). A fact without a
quote cannot exist, so "no evidence" can only be expressed as null / an empty list.
The quotes are then checked against the transcript in code (agents/evidence.py).

All fields are required (nullable where a fact may be absent): the model has to decide
explicitly for each one, instead of silently leaving keys out.
"""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "deal_insights.v1"

Framework = Literal["iso27001", "soc2", "tisax", "gdpr"]
OpenStage = Literal["discovery", "demo", "evaluation", "proposal", "negotiation"]
StakeholderRole = Literal[
    "economic_buyer", "champion", "decision_maker", "evaluator", "influencer", "blocker", "unknown"
]
ObjectionCategory = Literal[
    "price", "timing", "features", "competitor", "security", "authority", "resources", "other"
]
Side = Literal["us", "prospect", "unknown"]

Confidence = Annotated[float, Field(ge=0.0, le=1.0)]
# No length limits here on purpose: a quote that is too short or too long is a problem
# with ONE fact, so the evidence check drops that fact. A schema limit would instead
# reject the whole answer and cost a full retry.
Quote = Annotated[
    str,
    Field(
        description=(
            "Exact words copied character-for-character from the transcript: one contiguous "
            "excerpt of at least a few words, no speaker label, no '...', no paraphrasing."
        ),
    ),
]
ShortText = Annotated[str, Field(min_length=1, max_length=500)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Cited[T](_Model):
    value: T
    confidence: Confidence
    quote: Quote


class CompellingEvent(_Model):
    description: ShortText = Field(description="What forces a decision, e.g. a customer audit.")
    deadline: date | None = Field(
        description="Latest date implied, resolved against the call date. 'end of Q2 2027' -> "
        "2027-06-30. Null if no time was mentioned."
    )
    deadline_text: str | None = Field(description="The time expression as spoken, e.g. 'Q2'.")


class Budget(_Model):
    min_eur: int | None = Field(ge=0, description="Lower bound in whole euros, if stated.")
    max_eur: int | None = Field(ge=0, description="Upper bound in whole euros, if stated.")
    notes: str | None = Field(description="Scope of the budget, e.g. 'includes the audit'.")


class Stakeholder(_Model):
    name: ShortText
    title: str | None
    side: Side
    role: StakeholderRole


class Objection(_Model):
    category: ObjectionCategory
    summary: ShortText


class NextStep(_Model):
    action: ShortText
    owner_name: str | None = Field(description="Person who committed to it, if named.")
    owner_side: Side
    due_date: date | None = Field(description="Resolved against the call date, if any.")


class StageSuggestion(_Model):
    stage: OpenStage
    rationale: ShortText


class Meddpicc(_Model):
    """Free-text MEDDPICC summaries. Competition lives in DealInsights.competitors."""

    metrics: Cited[str] | None
    economic_buyer: Cited[str] | None
    decision_criteria: Cited[str] | None
    decision_process: Cited[str] | None
    paper_process: Cited[str] | None
    identified_pain: Cited[str] | None
    champion: Cited[str] | None


class DealInsights(_Model):
    pain_points: list[Cited[str]]
    frameworks: list[Cited[Framework]]
    compelling_event: Cited[CompellingEvent] | None
    budget: Cited[Budget] | None
    stakeholders: list[Cited[Stakeholder]]
    meddpicc: Meddpicc
    objections: list[Cited[Objection]]
    competitors: list[Cited[str]] = Field(
        description="Other vendors or consultants the prospect is evaluating. Not customers."
    )
    next_steps: list[Cited[NextStep]]
    stage_suggestion: Cited[StageSuggestion] | None
