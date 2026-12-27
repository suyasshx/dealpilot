"""Database schema. One file on purpose: the whole data model is readable top to bottom.

Conventions
- UUID primary keys for entities (safe to expose in the API); bigint identity for
  append-only log tables, where insertion order matters.
- Enum-like columns are `text` + CHECK constraint, not Postgres ENUM types:
  adding a value is a one-line constraint change instead of an ALTER TYPE dance.
- All timestamps are `timestamptz`, stored in UTC.
- Money is integer cents (EUR). No floats anywhere near prices.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names, so Alembic migrations can reference them.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
    }


def one_of(column: str, values: tuple[str, ...], name: str | None = None) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=name or f"{column}_valid")


def created_at_col() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


def updated_at_col() -> Mapped[datetime]:
    return mapped_column(server_default=func.now(), onupdate=func.now())


# --- Vocabularies -----------------------------------------------------------------------

DEAL_STAGES = (
    "discovery",
    "demo",
    "evaluation",
    "proposal",
    "negotiation",
    "closed_won",
    "closed_lost",
)
OPEN_DEAL_STAGES = DEAL_STAGES[:5]
FRAMEWORKS = ("iso27001", "soc2", "tisax", "gdpr")
RAW_EVENT_SOURCES = ("call_recorder", "email", "hubspot", "slack")
INTERACTION_KINDS = ("call", "email")
EXTRACTION_STATUSES = ("succeeded", "invalid", "budget_exceeded", "failed")
CHANGE_STATUSES = ("pending", "approved", "rejected", "superseded", "conflict")
CHANGE_RISKS = ("low", "high")
APPROVAL_DECISIONS = ("approve", "edit", "reject")
# Who can approve a change: a person in Slack or on the web, or the auto-apply policy.
APPROVER_TYPES = ("human_slack", "human_web", "policy")
# human_crm: an edit someone made in HubSpot. operator: a person running the CLI
# (replaying or skipping an outbox event, handing out an access token).
ACTOR_TYPES = ("system", "llm", *APPROVER_TYPES, "human_crm", "operator")
OUTBOX_EVENT_TYPES = ("upsert_deal", "set_deal_property")
# conflict: not written, because someone has changed the field in HubSpot.
# skipped: given up on by an operator. Neither blocks later events for the same deal.
OUTBOX_STATUSES = ("pending", "in_flight", "delivered", "dead", "conflict", "skipped")
# Statuses that hold back later events of the same aggregate (strict order per deal).
OUTBOX_UNFINISHED = ("pending", "in_flight", "dead")
SYNC_DIRECTIONS = ("out", "in")
SYNC_OUTCOMES = ("ok", "retry", "dead", "conflict", "echo_ignored", "ignored")
DOCUMENT_KINDS = ("follow_up_email", "proposal")
DOCUMENT_STATUSES = ("draft", "approved", "rejected", "superseded")
TOKEN_KINDS = ("personal", "session")
JOB_STATUSES = ("queued", "running", "succeeded", "dead")
JOB_RUN_OUTCOMES = ("succeeded", "failed", "lost_lease")


# --- CRM mirror ---------------------------------------------------------------------------


class User(Base):
    """A sales rep. Needed to route approvals to the right person in Slack."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text, unique=True)
    slack_user_id: Mapped[str | None] = mapped_column(Text, unique=True)
    hubspot_owner_id: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = created_at_col()

    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text)
    domain: Mapped[str | None] = mapped_column(Text, unique=True)
    industry: Mapped[str | None] = mapped_column(Text)
    employee_count: Mapped[int | None] = mapped_column(Integer)
    country: Mapped[str | None] = mapped_column(Text)
    hubspot_company_id: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()

    __table_args__ = (CheckConstraint("domain = lower(domain)", name="domain_lowercase"),)


class Contact(Base):
    __tablename__ = "contacts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    email: Mapped[str] = mapped_column(Text, unique=True)
    full_name: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    hubspot_contact_id: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()

    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)


class Deal(Base):
    """Our copy of the CRM deal. Typed columns so field-level diffs are straightforward."""

    __tablename__ = "deals"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text, server_default="discovery")
    amount_cents: Mapped[int | None] = mapped_column(BigInteger)
    close_date: Mapped[date | None] = mapped_column(Date)
    frameworks: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'::text[]"))
    compelling_event: Mapped[str | None] = mapped_column(Text)
    compelling_event_date: Mapped[date | None] = mapped_column(Date)
    next_step: Mapped[str | None] = mapped_column(Text)
    next_step_date: Mapped[date | None] = mapped_column(Date)
    # MEDDPICC. Competition is the `competitors` array below.
    metrics: Mapped[str | None] = mapped_column(Text)
    economic_buyer: Mapped[str | None] = mapped_column(Text)
    decision_criteria: Mapped[str | None] = mapped_column(Text)
    decision_process: Mapped[str | None] = mapped_column(Text)
    paper_process: Mapped[str | None] = mapped_column(Text)
    identified_pain: Mapped[str | None] = mapped_column(Text)
    champion: Mapped[str | None] = mapped_column(Text)
    competitors: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'::text[]"))
    # What the prospect said they can spend (BANT "B"); not the deal amount, which is ours.
    budget_min_eur: Mapped[int | None] = mapped_column(Integer)
    budget_max_eur: Mapped[int | None] = mapped_column(Integer)
    hubspot_deal_id: Mapped[str | None] = mapped_column(Text, unique=True)
    # Optimistic locking: SQLAlchemy adds "AND row_version = :old" to every UPDATE and
    # raises StaleDataError if someone else changed the row in between.
    row_version: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()

    __mapper_args__ = {"version_id_col": row_version}
    __table_args__ = (
        one_of("stage", DEAL_STAGES),
        CheckConstraint(
            "frameworks <@ ARRAY[" + ", ".join(f"'{f}'" for f in FRAMEWORKS) + "]::text[]",
            name="frameworks_valid",
        ),
        CheckConstraint("amount_cents IS NULL OR amount_cents >= 0", name="amount_non_negative"),
        CheckConstraint(
            "(budget_min_eur IS NULL OR budget_min_eur >= 0)"
            " AND (budget_max_eur IS NULL OR budget_max_eur >= 0)",
            name="budget_non_negative",
        ),
    )


# --- Ingestion ----------------------------------------------------------------------------


class RawEvent(Base):
    """Every authenticated inbound webhook, exactly as received. Immutable (DB trigger)."""

    __tablename__ = "raw_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text)
    # Exact request bytes: the signature can be re-verified and the payload re-parsed later.
    body: Mapped[bytes] = mapped_column(LargeBinary)
    body_sha256: Mapped[str] = mapped_column(Text)
    headers: Mapped[dict[str, Any]] = mapped_column()
    correlation_id: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        UniqueConstraint("source", "idempotency_key"),
        one_of("source", RAW_EVENT_SOURCES),
    )


class Interaction(Base):
    """A call or email, parsed from a raw event and matched to an account/deal."""

    __tablename__ = "interactions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    raw_event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_events.id"), unique=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"), index=True)
    deal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("deals.id"), index=True)
    kind: Mapped[str] = mapped_column(Text)
    # The sender's own ID (recorder call id / email Message-ID): a second dedupe layer
    # in case the same call arrives under two different delivery idempotency keys.
    source_ref: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column()
    participants: Mapped[list[Any]] = mapped_column()
    # Transcript rendered as "Speaker: text" lines, or the email body. Evidence quotes
    # from the LLM are checked against exactly this text.
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        UniqueConstraint("kind", "source_ref"),
        one_of("kind", INTERACTION_KINDS),
    )


# --- Extraction (M2) ---------------------------------------------------------------------


class Extraction(Base):
    __tablename__ = "extractions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    interaction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("interactions.id"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    schema_version: Mapped[str] = mapped_column(Text)
    insights: Mapped[dict[str, Any] | None] = mapped_column()
    # Fields the model filled but whose evidence quote is not in the transcript (nulled).
    dropped_fields: Mapped[list[Any]] = mapped_column(server_default=text("'[]'::jsonb"))
    input_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), server_default="0")
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        UniqueConstraint("interaction_id", "version"),
        one_of("status", EXTRACTION_STATUSES),
    )


class LlmCall(Base):
    """One row per API request (an extraction or a draft may take several: retries)."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    extraction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extractions.id"), index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documents.id"), index=True)
    purpose: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cache_read_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), server_default="0")
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        CheckConstraint("num_nonnulls(extraction_id, document_id) = 1", name="one_owner"),
    )


# --- Change proposals + human-in-the-loop (M3) ---------------------------------------------


class ProposedChange(Base):
    __tablename__ = "proposed_changes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    extraction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("extractions.id"))
    deal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("deals.id"), index=True)
    field: Mapped[str] = mapped_column(Text)
    old_value: Mapped[Any] = mapped_column(JSONB)
    new_value: Mapped[Any] = mapped_column(JSONB)
    evidence_quote: Mapped[str] = mapped_column(Text)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    risk: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()

    __table_args__ = (
        UniqueConstraint("extraction_id", "field"),
        one_of("status", CHANGE_STATUSES),
        one_of("risk", CHANGE_RISKS),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence_range"),
        Index(
            "ix_proposed_changes_pending", "deal_id", postgresql_where=text("status = 'pending'")
        ),
    )


class Approval(Base):
    """The final decision on one proposed change. One per change: decisions are not re-made."""

    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    proposed_change_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("proposed_changes.id"), unique=True
    )
    decision: Mapped[str] = mapped_column(Text)
    final_value: Mapped[Any] = mapped_column(JSONB)
    actor_type: Mapped[str] = mapped_column(Text)
    # A Slack user id, on the web the person's email address, or the policy's name.
    actor_id: Mapped[str] = mapped_column(Text)
    # The Slack interaction payload that carried the click, if any.
    raw_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("raw_events.id"))
    decided_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        one_of("decision", APPROVAL_DECISIONS),
        one_of("actor_type", APPROVER_TYPES),
    )


class ReviewMessage(Base):
    """The Slack message that asked a rep to review one extraction's proposed changes.
    Kept so the message can be updated in place as changes are decided."""

    __tablename__ = "review_messages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    extraction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("extractions.id"), unique=True)
    deal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("deals.id"), index=True)
    channel: Mapped[str] = mapped_column(Text)
    ts: Mapped[str] = mapped_column(Text)  # Slack's message id within the channel
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()


# --- Documents (M5) ---------------------------------------------------------------------------


class Document(Base):
    """A follow-up email or a proposal: drafted by DealPilot, decided by a person.

    `content` is the whole document as data (documents/content.py). Once approved, a row never
    changes again (DB trigger), so what a customer was sent can always be shown exactly.
    """

    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    deal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("deals.id"), index=True)
    kind: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)  # counts up per deal and kind
    status: Mapped[str] = mapped_column(Text, server_default="draft")
    # The call a follow-up email answers (the extraction whose decided changes it uses).
    extraction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extractions.id"), index=True
    )
    content: Mapped[dict[str, Any]] = mapped_column()
    pdf: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)  # only when asked for
    pdf_sha256: Mapped[str | None] = mapped_column(Text)
    # The model that wrote the text. None: written by code alone.
    model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column()
    # The Slack message that asks for the decision, to update it in place.
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()

    __table_args__ = (
        UniqueConstraint("deal_id", "kind", "version"),
        one_of("kind", DOCUMENT_KINDS),
        one_of("status", DOCUMENT_STATUSES),
        CheckConstraint(
            "(kind = 'follow_up_email') = (extraction_id IS NOT NULL)", name="email_has_call"
        ),
        CheckConstraint(
            "(kind = 'proposal') = (pdf IS NOT NULL AND pdf_sha256 IS NOT NULL)",
            name="proposal_has_pdf",
        ),
        CheckConstraint(
            "(status IN ('approved', 'rejected'))"
            " = (decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="decided_by_someone",
        ),
        # At most one open proposal per deal, and one open follow-up per call.
        Index(
            "uq_documents_open_proposal",
            "deal_id",
            unique=True,
            postgresql_where=text("kind = 'proposal' AND status = 'draft'"),
        ),
        Index(
            "uq_documents_open_follow_up",
            "extraction_id",
            unique=True,
            postgresql_where=text("kind = 'follow_up_email' AND status = 'draft'"),
        ),
    )


# --- CRM sync (M4) ---------------------------------------------------------------------------


class OutboxEvent(Base):
    """Side effects owed to the CRM, written in the same transaction as the approval.

    The relay (outbox/relay.py) delivers them at least once, strictly in `seq` order per
    aggregate_key: an event waits while an earlier one for the same deal is unfinished.
    """

    __tablename__ = "outbox"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Delivery order. Not created_at: two events can have the same time. Writers for a deal hold
    # its row lock while they insert, so for one deal, seq order is also commit order.
    seq: Mapped[int] = mapped_column(BigInteger, Identity())
    # Events with the same key are delivered strictly in order (e.g. "deal:<uuid>").
    aggregate_key: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    proposed_change_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("proposed_changes.id"))
    payload: Mapped[dict[str, Any]] = mapped_column()
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")  # every claim
    # Failed attempts that count toward the dead-letter limit. A 429 doesn't count: it is
    # about our request rate, not about this event.
    failures: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_until: Mapped[datetime | None] = mapped_column()
    locked_by: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    correlation_id: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    delivered_at: Mapped[datetime | None] = mapped_column()

    __table_args__ = (
        one_of("event_type", OUTBOX_EVENT_TYPES),
        one_of("status", OUTBOX_STATUSES),
        # "Is there an earlier unfinished event for this deal?" Dead rows are included:
        # a dead event holds back the events behind it until it is replayed or skipped.
        Index(
            "ix_outbox_unfinished",
            "aggregate_key",
            "seq",
            postgresql_where=text("status IN ('pending', 'in_flight', 'dead')"),
        ),
        # The claim scans only rows that can be claimed.
        Index(
            "ix_outbox_claimable",
            "next_attempt_at",
            postgresql_where=text("status IN ('pending', 'in_flight')"),
        ),
    )


class CrmSyncLog(Base):
    """One row per delivery attempt (out) and per processed HubSpot event (in)."""

    __tablename__ = "crm_sync_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    direction: Mapped[str] = mapped_column(Text)
    outbox_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("outbox.id"), index=True)
    raw_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("raw_events.id"))
    object_type: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(Text)
    property: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    # HubSpot's correlationId from an error response: what their support asks for.
    hubspot_correlation_id: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    occurred_at: Mapped[datetime] = created_at_col()

    __table_args__ = (
        one_of("direction", SYNC_DIRECTIONS),
        one_of("outcome", SYNC_OUTCOMES),
    )


# --- Job queue ------------------------------------------------------------------------------


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column()
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer)
    run_after: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_until: Mapped[datetime | None] = mapped_column()
    locked_by: Mapped[str | None] = mapped_column(Text)
    # Enqueueing the same logical job twice is a no-op (ON CONFLICT DO NOTHING).
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True)
    correlation_id: Mapped[str] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()
    finished_at: Mapped[datetime | None] = mapped_column()

    __table_args__ = (
        one_of("status", JOB_STATUSES),
        # The claim query scans only these rows; finished jobs never slow it down.
        Index(
            "ix_jobs_claimable",
            "run_after",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )


class JobRun(Base):
    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    worker_id: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column()
    finished_at: Mapped[datetime] = created_at_col()

    __table_args__ = (one_of("outcome", JOB_RUN_OUTCOMES),)


# --- Login (M7) -----------------------------------------------------------------------------


class AccessToken(Base):
    """What lets one person in. "personal": made with `dealpilot token create`, for the API and
    the login page. "session": what the login page swaps it for, kept in the browser's cookie.

    Only a hash is stored, so whoever reads this table can't log in with it.
    """

    __tablename__ = "access_tokens"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(Text)
    token_sha256: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = created_at_col()
    expires_at: Mapped[datetime] = mapped_column()
    revoked_at: Mapped[datetime | None] = mapped_column()

    __table_args__ = (one_of("kind", TOKEN_KINDS),)


# --- Audit -----------------------------------------------------------------------------------


class AuditLog(Base):
    """Append-only history of every state change (DB trigger blocks UPDATE/DELETE).

    Also the source of per-field history: "was this deal field edited by a human
    after time T?" is one indexed query here.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    occurred_at: Mapped[datetime] = created_at_col()
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[uuid.UUID] = mapped_column()
    field: Mapped[str | None] = mapped_column(Text)
    old_value: Mapped[Any] = mapped_column(JSONB)
    new_value: Mapped[Any] = mapped_column(JSONB)
    correlation_id: Mapped[str | None] = mapped_column(Text)
    context: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (
        one_of("actor_type", ACTOR_TYPES),
        Index("ix_audit_log_field_history", "entity_type", "entity_id", "field", "occurred_at"),
    )
