"""Delivering one outbox event to HubSpot.

The relay delivers at least once: a crash after HubSpot accepted a write but before the event
was marked delivered means the same event is sent again. So every step here is idempotent:

- Creating: the company and the deal are looked up by their unique dealpilot_* id first. If
  an earlier attempt created them, they are linked as they are: HubSpot may hold newer
  values by now, ours or a person's. Otherwise they are upserted by that id, so two
  attempts can never make two records. The association is a PUT.
- Writing a property: a guarded write. HubSpot has no conditional update (no If-Match), so we
  read the property first and compare it with the value the approval was based on:
      HubSpot holds the new value  -> already done (this is a redelivery): nothing to write
      HubSpot holds the old value  -> ask whether a person has changed the field since the
                                      conversation the change comes from. If so: conflict.
                                      If not: write the new value. (If that answer has
                                      another value, start over.)
      HubSpot holds anything else  -> someone changed it in HubSpot in the meantime:
                                      conflict, nothing overwritten
  M3's stale guard (changes/service.py) does the same against our own copy of the deal.
  What's left is the gap between the read and the write, milliseconds wide.

No database access here: the relay loads a Target before any HTTP call and stores the
result after, so no transaction stays open while HubSpot answers. Only a new deal's HubSpot
ids can't wait for the result: Target.store_ids stores them as soon as the deal exists.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from dealpilot.changes.fields import Json
from dealpilot.db.models import Account, Deal
from dealpilot.hubspot.client import (
    CrmClient,
    CrmPermanentError,
    CrmTransientError,
    PropertyValue,
)
from dealpilot.hubspot.mapping import (
    DEAL_FIELDS,
    company_properties,
    deal_properties,
    from_hubspot,
    same,
    to_hubspot,
)


@dataclass(frozen=True)
class Target:
    """What a delivery needs from the database, loaded before any HTTP call."""

    deal: Deal
    account: Account
    said_at: datetime  # what a person did in HubSpot after this wins (outbox/queue.py said_at)
    # Stores the HubSpot ids (deal, company) of a deal that had none yet.
    store_ids: Callable[[str, str], Awaitable[None]]
    # For each field with changes still waiting in the outbox: its value before the first of
    # them. A deal created now gets these values, and the queued changes then apply on top,
    # in order, each one finding exactly the value it expects.
    before_queue: dict[str, Json] = field(default_factory=dict)
    # Asked right before each write. After a long stall our lease has run out, and another
    # relay may have delivered this event and later ones: then we must not write any more.
    still_ours: Callable[[], bool] = lambda: True


@dataclass(frozen=True)
class Delivery:
    outcome: Literal["ok", "conflict"]
    hubspot_deal_id: str
    property: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


async def deliver(
    crm: CrmClient, event_type: str, payload: dict[str, Any], target: Target
) -> Delivery:
    deal_id, created = await ensure_deal(crm, target)
    if event_type == "upsert_deal":
        return Delivery("ok", deal_id, detail={"created": created})
    if event_type != "set_deal_property":
        raise CrmPermanentError(f"unknown outbox event type {event_type!r}")
    return await _guarded_write(crm, deal_id, payload, created, target)


async def ensure_deal(crm: CrmClient, target: Target) -> tuple[str, bool]:
    """The deal's HubSpot id, creating the deal (and its company) the first time.

    Returns (deal id, created). A deal that was linked once is never created again, even if
    it has since disappeared from HubSpot: someone deleted or merged it there, and recreating
    it would undo their decision.
    """
    deal, account = target.deal, target.account
    if deal.hubspot_deal_id is not None:
        return deal.hubspot_deal_id, False
    company_id = account.hubspot_company_id
    if company_id is None:
        company = await crm.find_company(str(account.id))
        if company is None:
            _check_lease(target)
            company = await crm.upsert_company(str(account.id), company_properties(account))
        company_id = company.id
    # Not linked yet, but an attempt that died before storing the id may have created it.
    record = await crm.find_deal(str(deal.id))
    created = record is None
    if record is None:
        _check_lease(target)
        record = await crm.upsert_deal(str(deal.id), deal_properties(deal, target.before_queue))
    await crm.associate_deal_with_company(record.id, company_id)
    # Stored now, because the property write that follows can fail for good, and without the
    # ids DealPilot ignores every edit made to this deal in HubSpot. Not earlier: a linked deal
    # returns at the top, so an association that failed would never be tried again.
    await target.store_ids(record.id, company_id)
    return record.id, created


def _check_lease(target: Target) -> None:
    if not target.still_ours():
        raise CrmTransientError("the lease ran out before the write")


def _holds(name: str, raw: str | None, value: Json) -> bool:
    """Is this what HubSpot's raw value says?"""
    try:
        return same(name, from_hubspot(name, raw), value)
    except ValueError:
        return False  # a value DealPilot can't even represent: certainly not ours


async def _guarded_write(
    crm: CrmClient,
    deal_id: str,
    payload: dict[str, Any],
    created: bool,
    target: Target,
    *,
    start_over: bool = True,
) -> Delivery:
    name = payload["field"]
    prop = DEAL_FIELDS[name].property
    old, new = payload["old"], payload["value"]

    record = await crm.get_deal(deal_id, [prop])
    if record is None:
        raise CrmPermanentError(
            f"HubSpot deal {deal_id} no longer exists (deleted or merged); not recreating it",
            status=404,
        )
    raw = record.properties.get(prop)
    detail: dict[str, Any] = {"field": name, "created": created}
    if _holds(name, raw, new):
        return Delivery("ok", deal_id, prop, {**detail, "already_applied": True})
    reason = f"expected {old!r}"
    if _holds(name, raw, old):
        # A person can have changed the field all the same: they typed this value, or put it
        # back. Asking costs a second request, so only now, right before a write.
        last = await crm.get_deal_property(deal_id, prop) or PropertyValue(None, None, None)
        if last.changed_at is not None and not _holds(name, last.value, old):
            # It changed between the two reads. Look again, once; if they still differ, later.
            if start_over:
                return await _guarded_write(
                    crm, deal_id, payload, created, target, start_over=False
                )
            raise CrmTransientError(f"{prop} changed between two reads")
        if last.person_at is None or last.person_at <= target.said_at:
            _check_lease(target)
            await crm.update_deal(deal_id, {prop: to_hubspot(name, new)})
            return Delivery("ok", deal_id, prop, {**detail, "written": True})
        reason = "changed by a person in the meantime"
    detail |= {"expected": old, "hubspot": raw, "ours": new, "reason": reason}
    return Delivery("conflict", deal_id, prop, detail)
