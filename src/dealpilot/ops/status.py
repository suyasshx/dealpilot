"""What an operator has to see, read from the tables DealPilot writes anyway.

Jobs, outbox events, model calls, dropped facts and decisions are all rows already, so this
needs no metrics server, and a number can't disagree with the data it is about. Read-only.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, exists, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dealpilot.db.models import (
    Approval,
    Extraction,
    Job,
    LlmCall,
    OutboxEvent,
    ProposedChange,
)
from dealpilot.outbox.admin import dead_events

# Longer than the slowest normal step: a local model needs about 8 minutes for one call.
STUCK_AFTER = timedelta(minutes=15)


@dataclass(frozen=True)
class Backlog:
    """Work that isn't finished: jobs, outbox events, or proposals waiting for a person."""

    open: int = 0
    stuck: int = 0  # ... for longer than STUCK_AFTER
    oldest: timedelta | None = None


@dataclass(frozen=True)
class JobInTrouble:
    id: str
    kind: str
    status: str
    age: timedelta
    error: str | None


@dataclass(frozen=True)
class ModelUse:
    purpose: str
    model: str
    calls: int
    cost_usd: Decimal
    median_ms: float
    p95_ms: float  # 19 of 20 calls were faster
    cut_off: int  # stopped at the token limit, or refused


@dataclass
class ExtractionQuality:
    runs: int = 0
    failed: int = 0
    kept: int = 0  # facts whose quote is in the transcript
    dropped: Counter[str] = field(default_factory=Counter)  # reason -> facts without one


@dataclass(frozen=True)
class Status:
    days: int
    jobs: Backlog = Backlog()
    outbox: Backlog = Backlog()  # what waits behind a dead event is open, but not stuck
    proposals: Backlog = Backlog()
    jobs_in_trouble: list[JobInTrouble] = field(default_factory=list)
    dead_jobs: int = 0
    dead_events: int = 0
    held_back: int = 0  # events that wait behind a dead one
    # Approved in these days, but not written: someone had changed it in HubSpot. By the day of
    # the approval, because the outbox doesn't keep when an event became a conflict.
    crm_conflicts: int = 0
    models: list[ModelUse] = field(default_factory=list)
    extractions: dict[str, ExtractionQuality] = field(default_factory=dict)  # by model + prompt
    decisions: dict[str, Counter[str]] = field(default_factory=dict)  # field -> outcome -> count


def alarms(s: Status) -> list[str]:
    """What needs a person now. Empty: all is well."""
    found = []
    if s.dead_jobs:
        found.append(f"{s.dead_jobs} dead job(s) in the last {s.days} days, listed below")
    if s.jobs.stuck:
        found.append(
            f"{s.jobs.stuck} job(s) open for more than {_minutes(STUCK_AFTER)} minutes: "
            "is the worker running?"
        )
    if s.dead_events:
        found.append(
            f"{s.dead_events} change(s) for HubSpot are dead and hold back {s.held_back} more: "
            "see `dealpilot outbox dead`"
        )
    if s.outbox.stuck:
        found.append(
            f"{s.outbox.stuck} change(s) for HubSpot open for more than {_minutes(STUCK_AFTER)} "
            "minutes: is the worker running, with HUBSPOT_ACCESS_TOKEN set?"
        )
    return found


async def load_status(session: AsyncSession, *, days: int) -> Status:
    since = func.now() - timedelta(days=days)
    dead = await dead_events(session)
    earlier = aliased(OutboxEvent)
    behind_a_dead_one = exists().where(
        earlier.aggregate_key == OutboxEvent.aggregate_key,
        earlier.seq < OutboxEvent.seq,
        earlier.status == "dead",
    )
    unfinished = Job.status.in_(("queued", "running"))
    # A dead job stays in the table, so it counts for as long as the report looks back.
    gave_up = and_(Job.status == "dead", Job.finished_at >= since)
    in_trouble = await session.scalars(
        select(Job)
        .where(or_(gave_up, and_(unfinished, Job.created_at < func.now() - STUCK_AFTER)))
        .order_by(Job.created_at)
        .limit(10)
    )
    now = await session.scalar(select(func.now()))
    assert now is not None
    return Status(
        days=days,
        jobs=await _backlog(session, Job, "queued", "running"),
        outbox=await _backlog(
            session, OutboxEvent, "pending", "in_flight", excuse=behind_a_dead_one
        ),
        proposals=await _backlog(session, ProposedChange, "pending"),
        jobs_in_trouble=[
            JobInTrouble(str(j.id), j.kind, j.status, now - j.created_at, j.last_error)
            for j in in_trouble
        ],
        dead_jobs=await session.scalar(select(func.count()).where(gave_up)) or 0,
        dead_events=len(dead),
        held_back=sum(row.blocked for row in dead),
        crm_conflicts=await session.scalar(
            select(func.count()).where(
                OutboxEvent.status == "conflict", OutboxEvent.created_at >= since
            )
        )
        or 0,
        models=await _models(session, since),
        extractions=await _extractions(session, since),
        decisions=await _decisions(session, since),
    )


async def _backlog(
    session: AsyncSession,
    table: type[Job] | type[OutboxEvent] | type[ProposedChange],
    *unfinished: str,
    excuse: ColumnElement[bool] | None = None,
) -> Backlog:
    """excuse: rows for which this is true are open, but not stuck."""
    stuck_rows = table.created_at < func.now() - STUCK_AFTER
    if excuse is not None:
        stuck_rows = and_(stuck_rows, ~excuse)
    row = await session.execute(
        select(
            func.count(),
            func.count().filter(stuck_rows),
            func.min(table.created_at),
            func.now(),
        ).where(table.status.in_(unfinished))
    )
    count, stuck, oldest, now = row.one()
    return Backlog(count, stuck, now - oldest if oldest else None)


async def _models(session: AsyncSession, since: object) -> list[ModelUse]:
    rows = await session.execute(
        select(
            LlmCall.purpose,
            LlmCall.model,
            func.count(),
            func.sum(LlmCall.cost_usd),
            func.percentile_cont(0.5).within_group(LlmCall.latency_ms),
            func.percentile_cont(0.95).within_group(LlmCall.latency_ms),
            func.count().filter(LlmCall.stop_reason.in_(("max_tokens", "refusal"))),
        )
        .where(LlmCall.created_at >= since)
        .group_by(LlmCall.purpose, LlmCall.model)
        .order_by(LlmCall.purpose, LlmCall.model)
    )
    return [ModelUse(*row) for row in rows]


async def _extractions(session: AsyncSession, since: object) -> dict[str, ExtractionQuality]:
    # Every fact has exactly one quote, wherever it sits in the answer.
    quotes = func.jsonb_path_query_array(Extraction.insights, literal_column("'strict $.**.quote'"))
    rows = await session.execute(
        select(
            Extraction.model,
            Extraction.prompt_version,
            Extraction.status,
            func.coalesce(func.jsonb_array_length(quotes), 0),
            Extraction.dropped_fields,
        ).where(Extraction.created_at >= since)
    )
    result: dict[str, ExtractionQuality] = defaultdict(ExtractionQuality)
    for model, prompt, status, kept, dropped in rows:
        quality = result[f"{model} {prompt}"]
        quality.runs += 1
        quality.failed += status != "succeeded"
        quality.kept += kept
        quality.dropped.update(fact["reason"] for fact in dropped)
    return dict(result)


async def _decisions(session: AsyncSession, since: object) -> dict[str, Counter[str]]:
    """What became of the proposals made since then."""
    rows = await session.execute(
        select(
            ProposedChange.field,
            ProposedChange.status,
            Approval.decision,
            Approval.actor_type,
            func.count(),
        )
        .outerjoin(Approval, Approval.proposed_change_id == ProposedChange.id)
        .where(ProposedChange.created_at >= since)
        .group_by(
            ProposedChange.field, ProposedChange.status, Approval.decision, Approval.actor_type
        )
    )
    result: dict[str, Counter[str]] = defaultdict(Counter)
    for name, status, decision, actor, count in rows:
        outcome = "unasked" if actor == "policy" else decision or status
        result[name][outcome] += count
    return dict(result)


def _minutes(span: timedelta) -> int:
    return int(span.total_seconds() // 60)
