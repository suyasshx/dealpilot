"""Job handler: one stored HubSpot event -> ignored, our own write, or someone's edit to apply.

The webhook is a doorbell, not the truth. HubSpot doesn't guarantee order, may deliver an
event twice and retries for a day, so an event only tells us which property of which deal to
look at. What counts is what HubSpot says now: the property's value, when it was set, and by
whom. From that:

  1. not a DealPilot property of a deal we synced  -> ignored
  2. our own app set it                            -> echo: our write coming back. If we hold
                                                      something else by now, we wait until no
                                                      write of ours is left that could explain
                                                      it, and then take HubSpot's value over
  3. we already applied an edit from that moment   -> ignored: a late or repeated event
  4. anything else is someone's edit               -> applied. The deal field takes HubSpot's
     value; a human_crm audit row is written with HubSpot's time (M3's conflict check reads
     it); pending proposals and queued writes for the field become conflicts, and the Slack
     messages are refreshed. Only those that are newer than the edit and start from its value
     stay: we can hear of an edit late.

An edit is never given up because HubSpot can't be read: while the token is rejected or
HubSpot is down, the job waits and tries again, without a limit.

No sync loop: nothing here writes to HubSpot.
"""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.changes.fields import FIELDS, Json
from dealpilot.changes.settled import draft_follow_up_if_settled
from dealpilot.db import audit
from dealpilot.db.models import (
    OUTBOX_UNFINISHED,
    AuditLog,
    CrmSyncLog,
    Deal,
    Extraction,
    Interaction,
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
    PropertyValue,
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
WRITING_RETRY_S = 30.0  # the relay isn't done with our own write yet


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

    # One event per deal at a time, so an older answer is never applied after a newer one. Not
    # the deal's row lock: an approval needs that, and it can't wait for HubSpot (Slack gives up
    # after 3 seconds).
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(str(event.objectId), 0)))
    )
    prop = event.propertyName or ""
    before = await _unfinished_writes(session, deal_id, name)
    now = await _ask(crm, lambda c: c.get_deal_property(str(event.objectId), prop))
    if now is None or now.changed_at is None:
        return "ignored", {"reason": "the deal no longer exists in HubSpot", "field": name}
    try:
        current = from_hubspot(name, now.value)
    except ValueError as exc:
        return "ignored", {"reason": f"a value DealPilot can't hold: {exc}", "field": name}
    detail: dict[str, Any] = {"field": name, "value": current}
    our_write = now.source is not None and now.source == str(event.appId)
    if not our_write and await _already_applied(session, deal_id, name, now.changed_at):
        return "ignored", {**detail, "reason": "this edit is already applied"}

    deal = await session.get(Deal, deal_id, with_for_update=True)  # as decide() does
    assert deal is not None
    old = FIELDS[name].to_json(getattr(deal, name))
    if our_write:
        if same(name, current, old):
            return "echo_ignored", {**detail, "reason": "DealPilot's own write"}
        # A write of ours may explain the difference, also one that has finished since we asked.
        if before or await _unfinished_writes(session, deal_id, name):
            raise RetryLater(WRITING_RETRY_S, f"a write of ours to {name} isn't finished yet")
        # An edit and a delivery crossed, and we were left with the edit while HubSpot has the
        # delivery. Or a newer write of ours was skipped. HubSpot is what people see, so its
        # value stands.
        setattr(deal, name, FIELDS[name].from_json(current))
        audit.record(
            session,
            actor_type="system",
            action="crm.resynced",
            entity_type="deal",
            entity_id=deal.id,
            field=name,
            old=old,
            new=current,
        )
        return "ok", {**detail, "old": old, "reason": "taken over from HubSpot"}
    conflicts = await _apply_edit(session, deal, name, old, current, now, before, event, ctx)
    return ("conflict" if conflicts else "ok"), {**detail, "old": old, "conflicts": conflicts}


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


class _Write(NamedTuple):
    """An approved change that isn't in HubSpot yet."""

    outbox_id: uuid.UUID
    old: Json
    new: Json
    # When the conversation behind it took place. A proposal's amount has none: there the
    # approval counts.
    said_at: datetime


async def _unfinished_writes(session: AsyncSession, deal_id: uuid.UUID, name: str) -> list[_Write]:
    """The approved changes to a field that aren't in HubSpot yet, oldest first."""
    rows = await session.execute(
        select(
            OutboxEvent.id,
            OutboxEvent.payload,
            ProposedChange.old_value,
            func.coalesce(Interaction.occurred_at, OutboxEvent.created_at),
        )
        .outerjoin(ProposedChange, ProposedChange.id == OutboxEvent.proposed_change_id)
        .outerjoin(Extraction, Extraction.id == ProposedChange.extraction_id)
        .outerjoin(Interaction, Interaction.id == Extraction.interaction_id)
        .where(
            OutboxEvent.aggregate_key == f"deal:{deal_id}",
            OutboxEvent.payload["field"].astext == name,
            OutboxEvent.status.in_(OUTBOX_UNFINISHED),
        )
        .order_by(OutboxEvent.seq)
    )
    # An event from before M4 has no "old"; its proposal does (as in the relay's _load).
    return [
        _Write(outbox_id, payload.get("old", proposed_from), payload["value"], said_at)
        for outbox_id, payload, proposed_from, said_at in rows
    ]


async def _already_applied(
    session: AsyncSession, deal_id: uuid.UUID, name: str, changed_at: datetime
) -> bool:
    found = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.entity_type == "deal",
            AuditLog.entity_id == deal_id,
            AuditLog.field == name,
            AuditLog.action == "crm.edit",
            AuditLog.occurred_at >= changed_at,
        )
        .limit(1)
    )
    return found is not None


async def _apply_edit(
    session: AsyncSession,
    deal: Deal,
    name: str,
    old: Json,
    new: Json,
    edit: PropertyValue,
    before: list[_Write],
    event: HubSpotEvent,
    ctx: JobContext,
) -> int:
    """Someone changed the field in HubSpot: take their value. Returns how many pending
    proposals for the field became conflicts.

    before: the writes that were on their way when we asked HubSpot about the edit. They count
    as they were then, even if one has finished since."""
    actor = edit.source or "hubspot"
    value = new  # what the field holds: their value, then each approved change that stands

    def stands(said_at: datetime, starts_from: Json) -> bool:
        """An approved or proposed change stands only if its conversation is newer than this
        edit (we can hear of one late) and it starts from the value the field holds. Otherwise
        it's older news, and never applied over a person's change."""
        return (
            edit.changed_at is not None
            and said_at > edit.changed_at
            and same(name, starts_from, value)
        )

    outdated = []
    unfinished = await _unfinished_writes(session, deal.id, name)
    for write in before + [w for w in unfinished if w not in before]:
        if stands(write.said_at, write.old):
            value = write.new
        elif write not in unfinished:
            break  # HubSpot may hold its value by now: the relay looks before it writes the rest
        else:
            outdated.append(write.outbox_id)
    await outbox.supersede(session, outdated, "edited in HubSpot before it was delivered")
    setattr(deal, name, FIELDS[name].from_json(value))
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
        occurred_at=edit.changed_at,  # when it happened in HubSpot, not when we heard
        context={
            "hubspot_deal_id": str(event.objectId),
            "property": event.propertyName,
            "event_id": str(event.eventId),
            "deal_holds": value,  # not the new value if a newer approval stands
        },
    )
    rows = await session.execute(
        select(ProposedChange, Interaction.occurred_at)
        .join(Extraction, Extraction.id == ProposedChange.extraction_id)
        .join(Interaction, Interaction.id == Extraction.interaction_id)
        .where(
            ProposedChange.deal_id == deal.id,
            ProposedChange.field == name,
            ProposedChange.status == "pending",
        )
        .with_for_update(of=ProposedChange)
    )
    pending = [change for change, said_at in rows if not stands(said_at, change.old_value)]
    for change in pending:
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
        await draft_follow_up_if_settled(
            session,
            extraction_id,
            correlation_id=ctx.correlation_id,
            max_attempts=ctx.settings.job_max_attempts,
        )
    await session.flush()  # surfaces a concurrent deal update (row_version) right here
    return len(pending)
