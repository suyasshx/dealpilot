"""Webhook payloads (our mock call recorder and email gateway) and their normalized form.

Payload models use extra="ignore": providers add fields over time, and a new field
must not turn into rejected webhooks. Fields we rely on are still strictly validated.
"""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field


def _normalize_email(value: str) -> str:
    value = value.strip().lower()
    local, _, domain = value.partition("@")
    if not local or "." not in domain:
        raise ValueError("not an email address")
    return value


Email = Annotated[str, AfterValidator(_normalize_email)]
NonEmpty = Annotated[str, Field(min_length=1)]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class CallParticipant(_Payload):
    name: NonEmpty
    email: Email


class TranscriptSegment(_Payload):
    speaker: NonEmpty  # as the recorder labels it, e.g. "Katrin Vogel" or "Speaker 3"
    start_ms: int = Field(ge=0)
    text: str


class CallCompleted(_Payload):
    event_type: Literal["call.completed"]
    call_id: NonEmpty
    title: str | None = None
    started_at: AwareDatetime
    duration_seconds: int = Field(ge=0)
    participants: list[CallParticipant] = Field(min_length=1)
    transcript: list[TranscriptSegment] = Field(min_length=1)


class EmailAddress(_Payload):
    name: str | None = None
    email: Email


class EmailMessage(_Payload):
    model_config = ConfigDict(populate_by_name=True)

    event_type: Literal["email.message"]
    message_id: NonEmpty
    thread_id: str | None = None
    subject: str | None = None
    sent_at: AwareDatetime
    from_: EmailAddress = Field(alias="from")
    to: list[EmailAddress] = Field(min_length=1)
    cc: list[EmailAddress] = Field(default_factory=list)
    body_text: NonEmpty


# --- Normalized form used by the worker ------------------------------------------------------


@dataclass(frozen=True)
class Participant:
    name: str | None
    email: str

    @property
    def domain(self) -> str:
        return self.email.rpartition("@")[2]


@dataclass(frozen=True)
class InteractionDraft:
    kind: Literal["call", "email"]
    source_ref: str
    title: str | None
    occurred_at: AwareDatetime
    participants: tuple[Participant, ...]
    content: str


def call_to_draft(call: CallCompleted) -> InteractionDraft:
    content = "\n".join(f"{seg.speaker}: {seg.text}" for seg in call.transcript)
    return InteractionDraft(
        kind="call",
        source_ref=call.call_id,
        title=call.title,
        occurred_at=call.started_at,
        participants=tuple(Participant(p.name, p.email) for p in call.participants),
        content=content,
    )


def email_to_draft(msg: EmailMessage) -> InteractionDraft:
    def fmt(addr: EmailAddress) -> str:
        return f"{addr.name} <{addr.email}>" if addr.name else addr.email

    header_lines = [f"From: {fmt(msg.from_)}", f"To: {', '.join(fmt(a) for a in msg.to)}"]
    if msg.cc:
        header_lines.append(f"Cc: {', '.join(fmt(a) for a in msg.cc)}")
    header_lines.append(f"Subject: {msg.subject or ''}")

    seen: dict[str, Participant] = {}
    for addr in [msg.from_, *msg.to, *msg.cc]:
        seen.setdefault(addr.email, Participant(addr.name, addr.email))

    return InteractionDraft(
        kind="email",
        source_ref=msg.message_id,
        title=msg.subject,
        occurred_at=msg.sent_at,
        participants=tuple(seen.values()),
        content="\n".join(header_lines) + "\n\n" + msg.body_text,
    )
