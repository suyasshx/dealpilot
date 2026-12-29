import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.core.config import Settings
from dealpilot.db import audit
from dealpilot.db.models import AuditLog, Job, JobRun
from dealpilot.worker import queue
from dealpilot.worker.runner import Worker
from dealpilot.worker.types import Handler, JobContext, PermanentError

Sessions = async_sessionmaker[AsyncSession]


async def add_job(sessions: Sessions, kind: str = "test", **kwargs: Any) -> uuid.UUID:
    async with sessions() as s, s.begin():
        job_id = await queue.enqueue(
            s, kind=kind, payload={"n": 1}, correlation_id="cid", max_attempts=3, **kwargs
        )
    assert job_id is not None
    return job_id


async def get_job(sessions: Sessions, job_id: uuid.UUID) -> Job:
    async with sessions() as s:
        return (await s.execute(select(Job).where(Job.id == job_id))).scalar_one()


async def runs(sessions: Sessions, job_id: uuid.UUID) -> list[str]:
    async with sessions() as s:
        rows = await s.execute(
            select(JobRun.outcome).where(JobRun.job_id == job_id).order_by(JobRun.id)
        )
        return list(rows.scalars())


async def make_due(sessions: Sessions, job_id: uuid.UUID) -> None:
    async with sessions() as s, s.begin():
        await s.execute(update(Job).where(Job.id == job_id).values(run_after=func.now()))


def worker_with(sessions: Sessions, settings: Settings, handler: Handler) -> Worker:
    return Worker(sessions, settings, {"test": handler}, worker_id="w1")


async def test_dedupe_key_makes_enqueue_idempotent(sessionmaker: Sessions) -> None:
    await add_job(sessionmaker, dedupe_key="once")
    async with sessionmaker() as s, s.begin():
        again = await queue.enqueue(
            s, kind="test", payload={}, correlation_id="c", max_attempts=3, dedupe_key="once"
        )
    assert again is None


async def test_concurrent_claims_never_get_the_same_job(sessionmaker: Sessions) -> None:
    a_id, b_id = await add_job(sessionmaker), await add_job(sessionmaker)
    lease = timedelta(minutes=5)
    # Three open transactions at once: SKIP LOCKED hands each job to exactly one of them.
    async with sessionmaker() as s1, sessionmaker() as s2, sessionmaker() as s3:
        first = await queue.claim(s1, worker_id="w1", lease=lease)
        second = await queue.claim(s2, worker_id="w2", lease=lease)
        third = await queue.claim(s3, worker_id="w3", lease=lease)
        await s1.commit()
        await s2.commit()
        await s3.commit()
    assert first is not None
    assert second is not None
    assert {first.id, second.id} == {a_id, b_id}
    assert third is None


async def test_success_commits_handler_writes_with_the_job(
    sessionmaker: Sessions, settings: Settings
) -> None:
    async def handler(s: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
        audit.record(
            s, actor_type="system", action="test.done", entity_type="job", entity_id=ctx.job_id
        )

    job_id = await add_job(sessionmaker)
    assert await worker_with(sessionmaker, settings, handler).run_once() is True

    job = await get_job(sessionmaker, job_id)
    assert job.status == "succeeded"
    assert job.attempts == 1
    assert job.finished_at is not None
    assert await runs(sessionmaker, job_id) == ["succeeded"]
    async with sessionmaker() as s:
        assert (await s.execute(select(AuditLog.action))).scalar_one() == "test.done"


async def test_failure_rolls_back_writes_then_retries_with_backoff_until_dead(
    sessionmaker: Sessions, settings: Settings
) -> None:
    async def handler(s: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
        audit.record(
            s, actor_type="system", action="half.done", entity_type="job", entity_id=ctx.job_id
        )
        raise RuntimeError("HubSpot said 503")

    job_id = await add_job(sessionmaker)
    # The wait is random, from zero up. With an hour as its limit it is never too short for us.
    hour = {"job_backoff_base_seconds": 3600.0, "job_backoff_cap_seconds": 3600.0}
    worker = worker_with(sessionmaker, settings.model_copy(update=hour), handler)

    assert await worker.run_once() is True
    job = await get_job(sessionmaker, job_id)
    assert job.status == "queued"
    assert job.last_error == "RuntimeError: HubSpot said 503"
    assert job.locked_by is None
    assert await worker.run_once() is False  # backoff: not due yet

    for _ in range(2):  # attempts 2 and 3 (max_attempts=3)
        await make_due(sessionmaker, job_id)
        assert await worker.run_once() is True

    job = await get_job(sessionmaker, job_id)
    assert job.status == "dead"
    assert job.attempts == 3
    assert job.finished_at is not None
    assert await runs(sessionmaker, job_id) == ["failed", "failed", "failed"]
    async with sessionmaker() as s:  # the handler's partial write never committed
        assert await s.scalar(select(func.count()).select_from(AuditLog)) == 0


async def test_permanent_error_skips_retries(sessionmaker: Sessions, settings: Settings) -> None:
    async def handler(s: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
        raise PermanentError("payload is garbage")

    job_id = await add_job(sessionmaker)
    await worker_with(sessionmaker, settings, handler).run_once()
    job = await get_job(sessionmaker, job_id)
    assert job.status == "dead"
    assert job.attempts == 1


async def test_unknown_job_kind_goes_dead(sessionmaker: Sessions, settings: Settings) -> None:
    job_id = await add_job(sessionmaker, kind="no-such-kind")
    await Worker(sessionmaker, settings, {}, worker_id="w1").run_once()
    job = await get_job(sessionmaker, job_id)
    assert job.status == "dead"
    assert "no handler registered" in (job.last_error or "")


async def test_expired_lease_is_reclaimed_and_late_finisher_is_rejected(
    sessionmaker: Sessions,
) -> None:
    job_id = await add_job(sessionmaker)
    async with sessionmaker() as s, s.begin():
        crashed = await queue.claim(s, worker_id="crashed", lease=timedelta(seconds=-1))
    assert crashed is not None

    async with sessionmaker() as s, s.begin():
        rescued = await queue.claim(s, worker_id="rescuer", lease=timedelta(minutes=5))
    assert rescued is not None
    assert rescued.id == job_id
    assert rescued.attempts == 2

    # The first worker wakes up and tries to finish: it no longer owns the job.
    async with sessionmaker() as s, s.begin():
        assert await queue.mark_succeeded(s, crashed) is False
    async with sessionmaker() as s, s.begin():
        assert await queue.mark_succeeded(s, rescued) is True
    assert (await get_job(sessionmaker, job_id)).status == "succeeded"


@pytest.mark.parametrize("attempts_used", [3])
async def test_job_reclaimed_after_last_attempt_crash_goes_dead(
    sessionmaker: Sessions, settings: Settings, attempts_used: int
) -> None:
    calls = 0

    async def handler(s: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
        nonlocal calls
        calls += 1

    job_id = await add_job(sessionmaker)
    async with sessionmaker() as s, s.begin():  # simulate: last attempt ran, worker died
        await s.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="running", attempts=attempts_used, lease_until=func.now() - timedelta(1))
        )
    await worker_with(sessionmaker, settings, handler).run_once()
    assert calls == 0
    assert (await get_job(sessionmaker, job_id)).status == "dead"


async def test_heartbeat_keeps_a_slow_job_from_being_reclaimed(
    sessionmaker: Sessions, settings: Settings
) -> None:
    """A job that runs longer than its lease must not be picked up by a second worker
    (seen live: a local-model extraction took ~6 minutes against a 5-minute lease)."""
    import asyncio

    started = asyncio.Event()
    calls = 0

    async def slow(s: AsyncSession, payload: dict[str, Any], ctx: JobContext) -> None:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(2.5)  # 2.5 leases long

    fast_lease = settings.model_copy(update={"job_lease_seconds": 1})
    job_id = await add_job(sessionmaker)
    first = Worker(sessionmaker, fast_lease, {"test": slow}, worker_id="w1")
    second = Worker(sessionmaker, fast_lease, {"test": slow}, worker_id="w2")

    running = asyncio.create_task(first.run_once())
    await started.wait()
    for _ in range(4):  # keep trying to steal it while it runs
        await asyncio.sleep(0.5)
        assert await second.run_once() is False
    await running

    job = await get_job(sessionmaker, job_id)
    assert job.status == "succeeded"
    assert job.attempts == 1
    assert calls == 1
    assert await runs(sessionmaker, job_id) == ["succeeded"]
