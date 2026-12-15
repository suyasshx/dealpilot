"""Postgres-backed job queue.

Why Postgres and not Redis: the job row is inserted in the same transaction as the data
that caused it, so "event stored but job lost" (or the reverse) can't happen. One less
service to run. See docs/DECISIONS.md, ADR-001.

Lifecycle:  queued --claim--> running --ok--> succeeded
                                   \\--error--> queued (run_after = now + backoff)
                                   \\--error, attempts used up / PermanentError--> dead
A worker that crashes leaves its job "running" with a lease that expires; the next
claim picks it up again. Every attempt writes a job_runs row.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db.models import Job, JobRun


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    attempts: int  # including this one
    max_attempts: int
    correlation_id: str
    worker_id: str
    started_at: datetime


async def enqueue(
    session: AsyncSession,
    *,
    kind: str,
    payload: dict[str, Any],
    correlation_id: str,
    max_attempts: int,
    dedupe_key: str | None = None,
    delay: timedelta | None = None,
) -> uuid.UUID | None:
    """Add a job inside the caller's transaction. Returns None if dedupe_key already exists."""
    stmt = (
        pg_insert(Job)
        .values(
            id=uuid.uuid4(),
            kind=kind,
            payload=payload,
            correlation_id=correlation_id,
            max_attempts=max_attempts,
            dedupe_key=dedupe_key,
            run_after=func.now() + (delay or timedelta()),
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(Job.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def claim(session: AsyncSession, *, worker_id: str, lease: timedelta) -> ClaimedJob | None:
    """Take the next due job, or None. Commit right after: the row lock is held only briefly.

    SQL, roughly:
        UPDATE jobs SET status='running', attempts=attempts+1, ...
        WHERE id = (SELECT id FROM jobs
                    WHERE (status='queued' AND run_after <= now())
                       OR (status='running' AND lease_until < now())   -- crashed worker
                    ORDER BY run_after LIMIT 1
                    FOR UPDATE SKIP LOCKED)
        RETURNING ...
    SKIP LOCKED makes concurrent workers pass over rows another worker is claiming
    instead of waiting on them, so each job goes to exactly one worker.
    """
    next_id = (
        select(Job.id)
        .where(
            or_(
                and_(Job.status == "queued", Job.run_after <= func.now()),
                and_(Job.status == "running", Job.lease_until < func.now()),
            )
        )
        .order_by(Job.run_after)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    stmt = (
        update(Job)
        .where(Job.id == next_id)
        .values(
            status="running",
            attempts=Job.attempts + 1,
            locked_by=worker_id,
            lease_until=func.now() + lease,
            updated_at=func.now(),
        )
        .returning(
            Job.id,
            Job.kind,
            Job.payload,
            Job.attempts,
            Job.max_attempts,
            Job.correlation_id,
            func.now(),
        )
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return None
    return ClaimedJob(
        id=row[0],
        kind=row[1],
        payload=row[2],
        attempts=row[3],
        max_attempts=row[4],
        correlation_id=row[5],
        worker_id=worker_id,
        started_at=row[6],
    )


def _still_ours(job: ClaimedJob) -> Any:
    # If our lease expired and another worker re-claimed the job, attempts or locked_by
    # changed. Then we must not overwrite its state.
    return and_(Job.id == job.id, Job.locked_by == job.worker_id, Job.attempts == job.attempts)


async def extend_lease(session: AsyncSession, job: ClaimedJob, lease: timedelta) -> bool:
    """Heartbeat: push lease_until forward while the job runs. False if no longer ours."""
    result = await session.execute(
        update(Job)
        .where(_still_ours(job), Job.status == "running")
        .values(lease_until=func.now() + lease, updated_at=func.now())
        .returning(Job.id)
    )
    return result.scalar_one_or_none() is not None


async def mark_succeeded(session: AsyncSession, job: ClaimedJob) -> bool:
    """Returns False if we lost the lease (the caller must then roll back its work)."""
    result = await session.execute(
        update(Job)
        .where(_still_ours(job))
        .values(status="succeeded", lease_until=None, finished_at=func.now(), updated_at=func.now())
        .returning(Job.id)
    )
    if result.scalar_one_or_none() is None:
        return False
    session.add(_run(job, "succeeded"))
    return True


async def mark_failed(
    session: AsyncSession,
    job: ClaimedJob,
    *,
    error: str,
    retry_in: timedelta | None,
    refund_attempt: bool = False,
) -> bool:
    """retry_in=None means dead. refund_attempt: this attempt doesn't count toward
    max_attempts (RetryLater). Returns False if we lost the lease."""
    values: dict[str, Any] = {
        "lease_until": None,
        "locked_by": None,
        "last_error": error[:4000],
        "updated_at": func.now(),
    }
    if retry_in is None:
        values |= {"status": "dead", "finished_at": func.now()}
    else:
        values |= {"status": "queued", "run_after": func.now() + retry_in}
    if refund_attempt:
        values["attempts"] = Job.attempts - 1
    result = await session.execute(
        update(Job).where(_still_ours(job)).values(**values).returning(Job.id)
    )
    if result.scalar_one_or_none() is None:
        return False
    session.add(_run(job, "failed", error))
    return True


async def record_lost_lease(session: AsyncSession, job: ClaimedJob) -> None:
    session.add(_run(job, "lost_lease", "lease expired before the job finished"))


def _run(job: ClaimedJob, outcome: str, error: str | None = None) -> JobRun:
    return JobRun(
        job_id=job.id,
        attempt=job.attempts,
        worker_id=job.worker_id,
        outcome=outcome,
        error=error[:4000] if error else None,
        started_at=job.started_at,
    )
