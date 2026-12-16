"""The outbox relay: delivers approved changes to HubSpot, at least once, in order per deal.

One attempt:
  tx1  claim the next deliverable event (commits at once; the lease protects it from here)
  tx2  read what the delivery needs (deal, account, the deal's queued changes); read-only
  ---  HTTP calls to HubSpot, with no transaction open. If they create the deal, its HubSpot
       ids are stored at once, so they are kept whatever the outcome is
  tx3  record the outcome: delivered / conflict / rescheduled / dead, an audit row for a
       conflict, and one crm_sync_log row for the attempt
If the process dies before tx3, no outcome is recorded: the lease expires, another claim
repeats the delivery, and the idempotent, guarded writes make that harmless.
Several relay loops (and processes) can run: SKIP LOCKED gives each event to one of them.
"""

import asyncio
import contextlib
import logging
import random
import time
import uuid
from dataclasses import asdict
from datetime import timedelta
from functools import partial
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.changes.fields import Json
from dealpilot.core.config import Settings
from dealpilot.core.logging import correlation_id_var
from dealpilot.db import audit
from dealpilot.db.models import (
    OUTBOX_UNFINISHED,
    Account,
    CrmSyncLog,
    Deal,
    OutboxEvent,
    ProposedChange,
)
from dealpilot.hubspot.client import CallRecord, CrmClient, CrmError, crm_calls
from dealpilot.hubspot.sync import Delivery, Target, deliver
from dealpilot.outbox import queue
from dealpilot.outbox.retry import after_failure
from dealpilot.worker.runner import default_worker_id
from dealpilot.worker.types import PermanentError

log = logging.getLogger(__name__)


class _LostLease(Exception):
    """Our lease expired and another relay claimed the event; record nothing of ours."""


class OutboxRelay:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        settings: Settings,
        crm: CrmClient,
        worker_id: str | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._crm = crm
        self._rng = rng
        self.worker_id = f"relay:{worker_id or default_worker_id()}"

    async def run_once(self) -> bool:
        """Deliver one event. False if there was nothing to do (or HubSpot asked us to wait)."""
        if self._crm.paused_for() > 0:
            return False  # don't claim events only to put them back
        lease_ends = time.monotonic() + self._settings.outbox_lease_seconds
        async with self._sessionmaker() as session, session.begin():
            event = await queue.claim(
                session,
                worker_id=self.worker_id,
                lease=timedelta(seconds=self._settings.outbox_lease_seconds),
            )
        if event is None:
            return False
        token = correlation_id_var.set(event.correlation_id or None)
        try:
            await self._attempt(event, lease_ends)
        finally:
            correlation_id_var.reset(token)
        return True

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                ran = await self.run_once()
            except Exception:
                log.exception("outbox relay loop error")  # e.g. a database blip during claim
                ran = False
            if not ran:
                wait = max(self._settings.worker_poll_interval_seconds, self._crm.paused_for())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=min(wait, 30))

    async def _attempt(self, event: queue.ClaimedEvent, lease_ends: float) -> None:
        calls: list[CallRecord] = []
        token = crm_calls.set(calls)  # the HubSpot client appends every request it makes
        started = time.perf_counter()
        try:
            target, payload = await self._load(event, lease_ends)
            result = await deliver(self._crm, event.event_type, payload, target)
        except Exception as exc:
            await self._failed(event, exc, calls, started)
            return
        finally:
            crm_calls.reset(token)
        await self._done(event, result, calls, started)

    async def _load(
        self, event: queue.ClaimedEvent, lease_ends: float
    ) -> tuple[Target, dict[str, Any]]:
        async with self._sessionmaker() as session:
            deal = await session.get(Deal, uuid.UUID(event.payload["deal_id"]))
            if deal is None:
                raise PermanentError(f"deal {event.payload['deal_id']} not found")
            account = await session.get(Account, deal.account_id)
            assert account is not None
            payload = dict(event.payload)
            if event.event_type == "set_deal_property" and "old" not in payload:
                # Written before M4: the proposal holds the value the approval was based on.
                payload["old"] = await _old_from_proposal(session, event.proposed_change_id)
            queued = await session.execute(
                select(OutboxEvent.payload, OutboxEvent.proposed_change_id)
                .where(
                    OutboxEvent.aggregate_key == event.aggregate_key,
                    OutboxEvent.event_type == "set_deal_property",
                    OutboxEvent.status.in_(OUTBOX_UNFINISHED),
                )
                .order_by(OutboxEvent.seq)
            )
            before_queue: dict[str, Json] = {}
            for queued_payload, change_id in queued:
                name = queued_payload["field"]
                if name not in before_queue:
                    before_queue[name] = (
                        queued_payload["old"]
                        if "old" in queued_payload
                        else await _old_from_proposal(session, change_id)
                    )
            said_at = await session.scalar(
                select(queue.said_at()).where(OutboxEvent.id == event.id)
            )
            assert said_at is not None
        target = Target(
            deal,
            account,
            said_at=said_at,
            store_ids=partial(self._store_ids, event, deal.id, account.id),
            before_queue=before_queue,
            still_ours=lambda: time.monotonic() < lease_ends,
        )
        return target, payload

    async def _store_ids(
        self,
        event: queue.ClaimedEvent,
        deal_id: uuid.UUID,
        account_id: uuid.UUID,
        hubspot_deal_id: str,
        hubspot_company_id: str,
    ) -> None:
        # Core UPDATEs, not ORM attribute changes: the deal's row_version is for decide()'s
        # optimistic lock, and storing an id shouldn't make a concurrent approval fail.
        async with self._sessionmaker() as session, session.begin():
            if not await queue.lock_if_ours(session, event):
                raise _LostLease  # the relay that has the event now stores what it finds
            await session.execute(
                update(Deal)
                .where(Deal.id == deal_id, Deal.hubspot_deal_id.is_(None))
                .values(hubspot_deal_id=hubspot_deal_id)
            )
            await session.execute(
                update(Account)
                .where(Account.id == account_id, Account.hubspot_company_id.is_(None))
                .values(hubspot_company_id=hubspot_company_id)
            )

    async def _done(
        self, event: queue.ClaimedEvent, result: Delivery, calls: list[CallRecord], started: float
    ) -> None:
        deal_id = uuid.UUID(event.payload["deal_id"])
        try:
            async with self._sessionmaker() as session, session.begin():
                if result.outcome == "conflict":
                    detail = result.detail
                    reason = (
                        f"conflict: HubSpot holds {detail['hubspot']!r} for {result.property}, "
                        f"{detail['reason']}; not overwritten"
                    )
                    ours = await queue.mark_conflict(session, event, reason)
                    audit.record(
                        session,
                        actor_type="system",
                        actor_id="outbox-relay",
                        action="crm.write_conflict",
                        entity_type="deal",
                        entity_id=deal_id,
                        field=detail.get("field"),
                        old=detail["expected"],
                        new=detail["ours"],
                        context={
                            "outbox_id": str(event.id),
                            "hubspot_value": detail["hubspot"],
                            "reason": detail["reason"],
                        },
                    )
                else:
                    ours = await queue.mark_delivered(session, event)
                if not ours:
                    raise _LostLease  # rolls back everything above
                session.add(
                    _sync_row(
                        event,
                        calls,
                        started,
                        outcome=result.outcome,
                        external_id=result.hubspot_deal_id,
                        prop=result.property,
                        detail=result.detail,
                    )
                )
        except _LostLease:
            await self._lost_lease(event, calls, started)
            return
        log.info(
            "outbox event delivered" if result.outcome == "ok" else "outbox event conflict",
            extra={
                "outbox_id": str(event.id),
                "seq": event.seq,
                "detail": _log_detail(result.detail),
            },
        )

    async def _failed(
        self, event: queue.ClaimedEvent, exc: Exception, calls: list[CallRecord], started: float
    ) -> None:
        decision = after_failure(
            exc,
            failures=event.failures,
            max_failures=self._settings.outbox_max_failures,
            base=self._settings.outbox_backoff_base_seconds,
            cap=self._settings.outbox_backoff_cap_seconds,
            rng=self._rng,
        )
        error = f"{type(exc).__name__}: {exc}"
        try:
            async with self._sessionmaker() as session, session.begin():
                if decision.action == "dead":
                    ours = await queue.mark_dead(session, event, error)
                else:
                    assert decision.delay is not None
                    ours = await queue.reschedule(
                        session, event, delay=decision.delay, error=error, failed=decision.counts
                    )
                if not ours:
                    raise _LostLease
                session.add(
                    _sync_row(
                        event,
                        calls,
                        started,
                        outcome="dead" if decision.action == "dead" else "retry",
                        correlation_id=exc.correlation_id if isinstance(exc, CrmError) else None,
                        detail={
                            "error": error[:1000],
                            "decision": decision.reason,
                            "retry_in_s": decision.delay,
                        },
                    )
                )
        except _LostLease:
            await self._lost_lease(event, calls, started)
            return
        extra = {
            "outbox_id": str(event.id),
            "seq": event.seq,
            "error": error,
            "decision": decision.reason,
            "retry_in_s": decision.delay,
        }
        if decision.action == "dead":
            log.error("outbox event dead", extra=extra)
        else:
            log.warning("outbox delivery failed, will retry", extra=extra)

    async def _lost_lease(
        self, event: queue.ClaimedEvent, calls: list[CallRecord], started: float
    ) -> None:
        # Our lease expired and another relay owns the event now; it will deliver it again.
        log.warning("outbox lease lost", extra={"outbox_id": str(event.id)})
        detail = {"error": "lease lost before recording the outcome"}
        async with self._sessionmaker() as session, session.begin():
            session.add(_sync_row(event, calls, started, outcome="retry", detail=detail))


async def _old_from_proposal(session: AsyncSession, change_id: uuid.UUID | None) -> Json:
    if change_id is None:
        return None
    change = await session.get(ProposedChange, change_id)
    return change.old_value if change is not None else None


def _sync_row(
    event: queue.ClaimedEvent,
    calls: list[CallRecord],
    started: float,
    *,
    outcome: str,
    external_id: str | None = None,
    prop: str | None = None,
    correlation_id: str | None = None,
    detail: dict[str, Any],
) -> CrmSyncLog:
    last = calls[-1] if calls else None
    return CrmSyncLog(
        direction="out",
        outbox_id=event.id,
        object_type="deal",
        external_id=external_id,
        property=prop,
        http_status=last.status if last else None,
        outcome=outcome,
        latency_ms=round((time.perf_counter() - started) * 1000),
        hubspot_correlation_id=correlation_id
        or next((c.correlation_id for c in reversed(calls) if c.correlation_id), None),
        detail={"attempt": event.attempts, "calls": [asdict(c) for c in calls], **detail},
    )


def _log_detail(detail: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in detail.items() if k in ("field", "created", "already_applied")}
