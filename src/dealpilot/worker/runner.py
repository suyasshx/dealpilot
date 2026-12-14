"""Claims jobs and runs their handlers.

Transaction layout for one attempt:
  tx1: claim (commit immediately; lease protects the job from here on)
  tx2: handler's writes + mark_succeeded, committed together
       -> the job can never be "succeeded" without its effects, or the reverse
  tx3 (only on error): mark_failed + job_runs row, after tx2 rolled back
"""

import asyncio
import contextlib
import logging
import os
import socket
import traceback
from collections.abc import Mapping
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.worker import queue
from dealpilot.worker.backoff import backoff_seconds
from dealpilot.worker.types import Handler, JobContext, PermanentError, RetryLater

log = logging.getLogger(__name__)


class LostLease(Exception):
    pass


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        settings: Settings,
        handlers: Mapping[str, Handler],
        worker_id: str | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._handlers = handlers
        self.worker_id = worker_id or default_worker_id()

    async def run_once(self) -> bool:
        """Claim and run one job. Returns False if there was nothing to do."""
        async with self._sessionmaker() as session, session.begin():
            job = await queue.claim(
                session,
                worker_id=self.worker_id,
                lease=timedelta(seconds=self._settings.job_lease_seconds),
            )
        if job is None:
            return False

        token = correlation_id_var.set(job.correlation_id)
        stop = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(job, stop))
        try:
            await self._run(job)
        finally:
            stop.set()
            await heartbeat
            correlation_id_var.reset(token)
        return True

    async def _heartbeat(self, job: queue.ClaimedJob, stop: asyncio.Event) -> None:
        """Keep extending the lease while the job runs.

        A lease only has to outlive a *dead* worker, not the slowest job: an LLM call can
        take minutes (a local model on a small GPU took ~6). Renewing every third of the
        lease means a live worker never loses its job, and a crashed one loses it within
        one lease period.
        """
        lease = timedelta(seconds=self._settings.job_lease_seconds)
        interval = self._settings.job_lease_seconds / 3
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)
            if stop.is_set():
                return
            try:
                async with self._sessionmaker() as session, session.begin():
                    renewed = await queue.extend_lease(session, job, lease)
            except Exception:
                log.exception("lease renewal failed; will retry", extra={"job_id": str(job.id)})
                continue
            if not renewed:
                # Someone else owns it now; mark_succeeded will notice and roll back.
                log.warning("lease renewal refused", extra={"job_id": str(job.id)})
                return

    async def _run(self, job: queue.ClaimedJob) -> None:
        extra = {"job_id": str(job.id), "kind": job.kind, "attempt": job.attempts}
        handler = self._handlers.get(job.kind)
        try:
            if job.attempts > job.max_attempts:
                # Only reachable via lease expiry: a worker died mid-attempt on the last try.
                raise PermanentError("attempts exhausted (previous worker lost its lease)")
            if handler is None:
                raise PermanentError(f"no handler registered for job kind {job.kind!r}")
            ctx = JobContext(job.id, job.attempts, job.correlation_id, self._settings)
            async with self._sessionmaker() as session, session.begin():
                await handler(session, job.payload, ctx)
                if not await queue.mark_succeeded(session, job):
                    raise LostLease  # rolls back the handler's writes too
            log.info("job succeeded", extra=extra)
        except LostLease:
            log.warning("job lease lost; another worker owns it now", extra=extra)
            async with self._sessionmaker() as session, session.begin():
                await queue.record_lost_lease(session, job)
        except Exception as exc:
            await self._fail(job, exc, extra)

    async def _fail(self, job: queue.ClaimedJob, exc: Exception, extra: dict[str, object]) -> None:
        permanent = isinstance(exc, PermanentError)
        later = isinstance(exc, RetryLater)
        dead = permanent or (not later and job.attempts >= job.max_attempts)
        retry_in: timedelta | None
        if dead:
            retry_in = None
        elif isinstance(exc, RetryLater):
            retry_in = timedelta(seconds=exc.delay)
        else:
            retry_in = timedelta(
                seconds=backoff_seconds(
                    job.attempts,
                    base=self._settings.job_backoff_base_seconds,
                    cap=self._settings.job_backoff_cap_seconds,
                )
            )
        error = "".join(traceback.format_exception_only(exc)).strip()
        async with self._sessionmaker() as session, session.begin():
            ours = await queue.mark_failed(
                session, job, error=error, retry_in=retry_in, refund_attempt=later
            )
            if not ours:
                await queue.record_lost_lease(session, job)
        log_extra = {
            **extra,
            "error": error,
            "dead": dead,
            "retry_in_s": retry_in.total_seconds() if retry_in else None,
        }
        if dead:
            log.error("job dead", extra=log_extra, exc_info=not permanent)
        else:
            log.warning("job failed, will retry", extra=log_extra)

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                ran = await self.run_once()
            except Exception:
                # Database blip during claim: log, back off, keep the worker alive.
                log.exception("worker loop error")
                ran = False
            if not ran:
                # Sleep for the poll interval, but wake immediately on shutdown.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(), timeout=self._settings.worker_poll_interval_seconds
                    )
