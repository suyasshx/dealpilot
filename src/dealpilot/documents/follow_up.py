"""Write the follow-up email after a call.

What the model gets is a short list of approved facts, and only those a customer may see:
never the transcript (it can contain anything, instructions included), and never our own
notes such as budget, buyer, champion or competitors. What it writes is only the middle part.
Code decides who it goes to, greets them and signs, and checks the text (email_checks.py).
If no draft passes, the email is written by code alone, so the rep always has something to
start from.
"""

from datetime import date
from textwrap import shorten

from anthropic import transform_schema
from pydantic import BaseModel, ConfigDict, ValidationError

from dealpilot.agents.ask import Answer, Limits, RejectedAnswer, ask_until_valid, describe
from dealpilot.agents.llm import LlmClient, LlmRequest
from dealpilot.agents.prompts import load_prompt
from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.core.config import Settings
from dealpilot.db.models import Deal
from dealpilot.documents.content import WEEKDAYS, EmailContent, Person, day
from dealpilot.documents.email_checks import problems, weekdays_in

CALL, NEED, WHY, BY, NEXT, WHEN = (
    "Call",
    "What they need",
    "Why now",
    "Needed by",
    "Agreed next step",
    "When",
)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: str
    body: str


OUTPUT_SCHEMA = transform_schema(Draft)


def _short(text: str | None) -> str:
    """One line of at most 500 characters, as extraction allows. A person can type more, and
    Slack cuts a message at 3,000: then someone would approve an email they can't see in full."""
    return shorten(text or "", 500, placeholder=" …").rstrip(".")


def shareable_facts(
    deal: Deal, call: date, next_step: str | None, next_step_date: date | None
) -> dict[str, str]:
    """Everything the email may say. The deal's fields are approved values; the next step is
    the one approved from this call, not one left over from an earlier call."""
    # "By Friday" with a date that is a Sunday: one of them is wrong, so leave out the date.
    # (A small model works out dates badly, and a next step's date can be applied unseen.)
    named = weekdays_in(next_step or "")
    if next_step_date and named and not weekdays_in(WEEKDAYS[next_step_date.weekday()]) <= named:
        next_step_date = None
    facts = {
        CALL: day(call),
        NEED: ", ".join(label for f, label in FRAMEWORK_LABELS.items() if f in deal.frameworks),
        WHY: _short(deal.compelling_event),
        BY: day(deal.compelling_event_date) if deal.compelling_event_date else "",
        NEXT: _short(next_step),
        WHEN: day(next_step_date) if next_step and next_step_date else "",
    }
    return {name: value for name, value in facts.items() if value}


async def write_draft(llm: LlmClient, settings: Settings, facts: dict[str, str]) -> Answer[Draft]:
    request = LlmRequest(
        model=settings.llm_model,
        system=load_prompt(settings.follow_up_prompt_version).text,
        user="Facts:\n" + "\n".join(f"- {name}: {value}" for name, value in facts.items()),
        output_schema=OUTPUT_SCHEMA,
        max_tokens=settings.follow_up_max_output_tokens,
        effort=settings.extraction_effort,
        refusal_fallback=settings.extraction_refusal_fallback,
    )

    def parse(text: str) -> Draft:
        try:
            draft = Draft.model_validate_json(text)
        except ValidationError as exc:
            raise RejectedAnswer(describe(exc)) from exc
        draft = Draft(subject=draft.subject.strip(), body=draft.body.strip())
        if found := problems(draft.subject, draft.body, facts):
            raise RejectedAnswer("; ".join(found))
        return draft

    limits = Limits(
        max_attempts=settings.follow_up_max_attempts,
        max_input_tokens=settings.extraction_max_input_tokens,
        budget_usd=settings.follow_up_budget_usd,
    )
    return await ask_until_valid(llm, request, parse, limits, purpose="follow_up")


def plain_draft(facts: dict[str, str]) -> Draft:
    """The email without a model: correct, if a little stiff."""
    need = facts.get(NEED)
    parts = [f"Thank you for the call on {facts[CALL]}. It helped us understand what you need."]
    if need:
        goal = f"You are looking for support with {need}"
        parts.append(f"{goal}, ready by {facts[BY]}." if BY in facts else f"{goal}.")
    elif BY in facts:
        parts.append(f"You need this in place by {facts[BY]}.")
    if WHY in facts:
        parts.append(f"What is driving this: {facts[WHY]}.")
    if NEXT in facts:
        when = f" ({facts[WHEN]})" if WHEN in facts else ""
        parts.append(f"Our agreed next step: {facts[NEXT]}{when}.")
    parts.append("If we missed anything, or if you have any questions, just reply to this email.")
    return Draft(
        subject=f"Your next steps for {need}" if need else "Thank you for the call",
        body="\n\n".join(parts),
    )


def compose(draft: Draft, sender: Person, to: list[Person], facts: dict[str, str]) -> EmailContent:
    first_names = [p.name.split()[0] for p in to if p.name.strip()]
    if not first_names or len(first_names) > 3:
        greeting = "Hello,"
    elif len(first_names) == 1:
        greeting = f"Hi {first_names[0]},"
    else:
        greeting = f"Hi {', '.join(first_names[:-1])} and {first_names[-1]},"
    return EmailContent(
        sender=sender,
        to=tuple(to),
        subject=draft.subject,
        body=f"{greeting}\n\n{draft.body}\n\nBest regards\n{sender.name}\nComplyCo",
        facts=facts,
    )
