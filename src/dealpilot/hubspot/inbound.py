"""Job handler: one stored HubSpot event -> ignored, an echo, or someone's edit to apply.

The webhook is a doorbell, not the truth. HubSpot doesn't guarantee order, may deliver an
event twice and retries for a day, so by the time we process an event its value may be old.
We read the property's current value from HubSpot, and when it was set, and decide from that:

  1. not a DealPilot property of a deal we synced   -> ignored
  2. the event's value is no longer current         -> ignored as stale: a newer change
                                                       exists, and it has its own event
  3. HubSpot holds what DealPilot holds             -> echo: our own write coming back,
                                                       or someone typing the same value
  4. HubSpot holds a value that an unfinished
     outbox change for this field starts from
     or sets                                        -> echo: HubSpot is just behind our own
                                                       queue (an older write of ours)
  5. anything else: someone else's edit             -> applied. The deal field takes
     HubSpot's value; a human_crm audit row is written with HubSpot's time (M3's conflict
     check reads it); pending proposals and queued writes for the field become conflicts,
     and the Slack messages are refreshed.

An edit is never given up because HubSpot can't be read: while the token is rejected or
HubSpot is down, the job waits and tries again, without a limit.

No sync loop: nothing here writes to HubSpot, and our own writes are recognized by value,
which doesn't depend on HubSpot's (undocumented) changeSource/sourceId vocabulary.
"""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.fields import FIELDS, Json
from dealpilot.db import audit
from dealpilot.db.models import (
    OUTBOX_UNFINISHED,
    AuditLog,
    CrmSyncLog,
    Deal,
    OutboxEvent,
    ProposedChange,
    RawEvent,
)
from dealpilot.hubspot.client import (
    CallRecord,
    CrmClient,
    CrmPermanentError,
    CrmRateLimited,
    CrmTransientError,
    crm_calls,
)
from dealpilot.hubspot.events import HubSpotEvent
from dealpilot.hubspot.mapping import (
    DEAL_ID_PROPERTY,
    FIELD_BY_PROPERTY,
    from_hubspot,
    same,
)
from dealpilot.outbox import queue as outbox
from dealpilot.worker.kinds import REFRESH_REVIEW
from dealpilot.worker.queue import enqueue
from dealpilot.worker.types import Handler, JobContext, PermanentError, RetryLater

log = logging.getLogger(__name__)

# How long an event waits before another look. None of these uses up the job's attempts.
TOKEN_RETRY_S = 300.0  # no token, or HubSpot rejects it: someone has to fix that
OUTAGE_RETRY_S = 30.0  # 5xx, timeout, no connection
CREATING_RETRY_S = 30.0  # the relay hasn't stored the new deal's HubSpot id yet
CHANGED_RETRY_S = 1.0  # the deal changed here while HubSpot was answering


def make_hubspot_handler(crm: CrmClient | None) -> Handler:
    async def process_hubspot_event(
        session: AsyncSession, payload: dict[str, Any], ctx: JobContext
    ) -> None:
        raw = await session.get(RawEvent, uuid.UUID(payload["raw_event_id"]))
        if raw is None:
            raise PermanentError(f"raw event {payload['raw_event_id']} not found")
        event = HubSpotEvent.model_validate_json(raw.body)
        calls: list[CallRecord] = []
        token = crm_calls.set(calls)
        started = time.perf_counter()
        try:
            outcome, detail = await _process(session, event, crm, ctx)
        finally:
            crm_calls.reset(token)
        session.add(
            CrmSyncLog(
                direction="in",
                raw_event_id=raw.id,
                object_type="deal",
                external_id=str(event.objectId),
                property=event.propertyName,
                http_status=calls[-1].status if calls else None,
                outcome=outcome,
                latency_ms=round((time.perf_counter() - started) * 1000),
                detail={
                    "event_id": str(event.eventId),
                    "occurred_at": event.occurred.isoformat(),
                    "change_source": event.changeSource,
                    "source_id": event.sourceId,
                    "calls": [asdict(c) for c in calls],
                    **detail,
                },
            )
        )
        log.info("hubspot event processed", extra={"outcome": outcome, "detail": detail})

    return process_hubspot_event


async def _process(
    session: AsyncSession, event: HubSpotEvent, crm: CrmClient | None, ctx: JobContext
) -> tuple[str, dict[str, Any]]:
    """Returns (crm_sync_log outcome, detail)."""
    portal = ctx.settings.hubspot_portal_id
    if portal is not None and event.portalId != portal:
        return "ignored", {"reason": f"event from portal {event.portalId}, not ours"}
    if not event.is_deal_property_change:
        return "ignored", {"reason": f"not a deal property change ({event.type})"}
    name = FIELD_BY_PROPERTY.get(event.propertyName or "")
    if name is None:
        return "ignored", {"reason": f"{event.propertyName} is not a DealPilot property"}
    deal_id, creating = await _find_deal(session, str(event.objectId))
    if deal_id is None:
        if creating and not event.is_our_own_write and await _is_ours(session, crm, event):
            raise RetryLater(CREATING_RETRY_S, "DealPilot hasn't stored this deal's id yet")
        return "ignored", {"reason": "not a deal DealPilot synced", "field": name}

    # Note what we hold and what we have queued before asking HubSpot: the relay may finish a
    # write while HubSpot answers, and then an old value of ours would look like an edit.
    deal = await session.get(Deal, deal_id)
    assert deal is not None
    version = deal.row_version
    ours = FIELDS[name].to_json(getattr(deal, name))
    queued = await _queued_values(session, deal.id, name)
    prop = event.propertyName or ""
    now = await _ask(crm, lambda c: c.get_deal_property(str(event.objectId), prop))
    if now is None:
        return "ignored", {"reason": "the deal no longer exists in HubSpot", "field": name}
    try:
        current = from_hubspot(name, now.value)
        announced = from_hubspot(name, event.propertyValue)
    except ValueError as exc:
        return "ignored", {"reason": f"a value DealPilot can't hold: {exc}", "field": name}
    detail: dict[str, Any] = {"field": name, "value": current}
    if not same(name, announced, current):
        return "ignored", {**detail, "reason": "stale: changed again since this event"}

    if same(name, current, ours):
        if not await _set_again_by_a_person(session, deal.id, name, now.changed_at):
            return "echo_ignored", {**detail, "reason": "HubSpot holds DealPilot's value"}
    elif any(same(name, current, value) for value in queued):
        return "echo_ignored", {**detail, "reason": "HubSpot is behind DealPilot's queued write"}

    # Someone's edit. Only now lock the deal, as decide() does: HubSpot can take seconds to
    # answer, and an approval (Slack waits 3 s) must not wait for that. If the deal changed in
    # the meantime, everything above may be out of date, so start over.
    deal = (
        await session.execute(
            select(Deal)
            .where(Deal.id == deal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if deal.row_version != version:
        raise RetryLater(CHANGED_RETRY_S, "the deal changed while HubSpot was answering")
    occurred = now.changed_at or event.occurred
    conflicts = await _apply_edit(session, deal, name, ours, current, occurred, event, ctx)
    return ("conflict" if conflicts else "ok"), {**detail, "old": ours, "conflicts": conflicts}


async def _ask[T](crm: CrmClient | None, question: Callable[[CrmClient], Awaitable[T]]) -> T:
    """Ask HubSpot something. If it can't answer now, the job waits and tries again for as long
    as it takes: HubSpot already got its 200, so it won't send the event a second time."""
    if crm is None:
        raise RetryLater(TOKEN_RETRY_S, "HUBSPOT_ACCESS_TOKEN is not set: can't ask HubSpot")
    try:
        return await question(crm)
    except CrmRateLimited as exc:
        raise RetryLater(exc.retry_after, str(exc)) from exc
    except CrmTransientError as exc:
        raise RetryLater(max(exc.min_delay, OUTAGE_RETRY_S), str(exc)) from exc
    except CrmPermanentError as exc:
        if exc.status in (401, 403):
            raise RetryLater(TOKEN_RETRY_S, str(exc)) from exc
        raise PermanentError(str(exc)) from exc


async def _find_deal(session: AsyncSession, hubspot_id: str) -> tuple[uuid.UUID | None, bool]:
    """Our deal with this HubSpot id, and whether any deal of ours is still being created there.
    One query, so a deal can't get its id between the two answers."""
    linked = select(Deal.id).where(Deal.hubspot_deal_id == hubspot_id).scalar_subquery()
    creating = exists().where(
        Deal.hubspot_deal_id.is_(None),
        OutboxEvent.aggregate_key == func.concat("deal:", Deal.id),
        OutboxEvent.status.in_(OUTBOX_UNFINISHED),
    )
    deal_id, being_created = (await session.execute(select(linked, creating))).one()
    return deal_id, bool(being_created)


async def _is_ours(session: AsyncSession, crm: CrmClient | None, event: HubSpotEvent) -> bool:
    """Did DealPilot create this deal, without having stored its HubSpot id yet? HubSpot's
    events can arrive before that, and a person can be quick to edit a new deal."""
    hubspot_id = str(event.objectId)
    record = await _ask(crm, lambda c: c.get_deal(hubspot_id, [DEAL_ID_PROPERTY]))
    try:
        deal_id = uuid.UUID((record.properties.get(DEAL_ID_PROPERTY) if record else None) or "")
    except ValueError:
        return False  # a deal someone made in HubSpot
    row = (
        await session.execute(select(Deal.hubspot_deal_id).where(Deal.id == deal_id))
    ).one_or_none()
    return row is not None and row[0] in (None, hubspot_id)


async def _set_again_by_a_person(
    session: AsyncSession, deal_id: uuid.UUID, name: str, changed_at: datetime | None
) -> bool:
    """The value is the one we hold, but was it set again since? When the last change we know of
    was a person's, a newer one can only be a person's too: changed, and changed back. That
    is an edit as well, newer than any call before it."""
    last = (
        await session.execute(
            select(AuditLog.actor_type, AuditLog.occurred_at)
            .where(
                AuditLog.entity_type == "deal",
                AuditLog.entity_id == deal_id,
                AuditLog.field == name,
                AuditLog.action.in_(("crm.edit", "deal.field_updated")),
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if last is None or changed_at is None or last.actor_type != "human_crm":
        return False
    return bool(changed_at > last.occurred_at)


async def _queued_values(session: AsyncSession, deal_id: uuid.UUID, name: str) -> list[Json]:
    """Every value HubSpot can hold because of our unfinished writes to this field: the one
    the first of them starts from, and the one each of them sets. (A write may have reached
    HubSpot without being marked delivered yet.)"""
    rows = await session.execute(
        select(OutboxEvent.payload, OutboxEvent.proposed_change_id)
        .where(
            OutboxEvent.aggregate_key == f"deal:{deal_id}",
            OutboxEvent.event_type == "set_deal_property",
            OutboxEvent.status.in_(OUTBOX_UNFINISHED),
        )
        .order_by(OutboxEvent.seq)
    )
    values: list[Json] = []
    for payload, change_id in rows:
        if payload["field"] != name:
            continue
        if not values and "old" in payload:
            values.append(payload["old"])
        elif not values:  # written before M4: the proposal holds the old value
            change = await session.get(ProposedChange, change_id) if change_id else None
            values.append(change.old_value if change is not None else None)
        values.append(payload["value"])
    return values


async def _apply_edit(
    session: AsyncSession,
    deal: Deal,
    name: str,
    old: Json,
    new: Json,
    occurred: datetime,
    event: HubSpotEvent,
    ctx: JobContext,
) -> int:
    """Someone changed the field in HubSpot: take their value. Returns how many pending
    proposals for the field became conflicts."""
    actor = event.sourceId or event.changeSource or "hubspot"
    setattr(deal, name, FIELDS[name].from_json(new))
    audit.record(
        session,
        actor_type="human_crm",
        actor_id=actor,
        action="crm.edit",
        entity_type="deal",
        entity_id=deal.id,
        field=name,
        old=old,
        new=new,
        occurred_at=occurred,  # when it happened in HubSpot, not when we heard
        context={
            "hubspot_deal_id": str(event.objectId),
            "property": event.propertyName,
            "change_source": event.changeSource,
            "event_id": str(event.eventId),
        },
    )
    await outbox.supersede(session, deal.id, name, "edited in HubSpot before it was delivered")
    pending = list(
        (
            await session.execute(
                select(ProposedChange)
                .where(
                    ProposedChange.deal_id == deal.id,
                    ProposedChange.field == name,
                    ProposedChange.status == "pending",
                )
                .with_for_update()
            )
        ).scalars()
    )
    for change in pending:
        # The conversation behind the proposal is older news than this edit: never apply it
        # over a person's change. (decide() would also refuse it now: the deal no longer
        # holds the proposal's old value.)
        change.status = "conflict"
        audit.record(
            session,
            actor_type="human_crm",
            actor_id=actor,
            action="change.conflict",
            entity_type="proposed_change",
            entity_id=change.id,
            field=name,
            old=change.old_value,
            new=new,
            context={"reason": "edited in HubSpot", "proposed": change.new_value},
        )
    for extraction_id in {c.extraction_id for c in pending}:
        await enqueue(
            session,
            kind=REFRESH_REVIEW,
            payload={"extraction_id": str(extraction_id)},
            correlation_id=ctx.correlation_id,
            max_attempts=ctx.settings.job_max_attempts,
        )
    await session.flush()  # surfaces a concurrent deal update (row_version) right here
    return len(pending)
