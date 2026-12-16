"""Delivering one outbox event to (a fake) HubSpot: creation, guarded writes, conflicts."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dealpilot.db.models import Account, Deal
from dealpilot.hubspot.client import CrmPermanentError, CrmTransientError, PropertyValue
from dealpilot.hubspot.mapping import ACCOUNT_ID_PROPERTY, DEAL_ID_PROPERTY
from dealpilot.hubspot.sync import Target, deliver
from tests.conftest import HUBSPOT_APP
from tests.fakes import FakeCrm

DEAL_ID = uuid.UUID(int=1)
ACCOUNT_ID = uuid.UUID(int=2)
SAID_AT = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def target(*, deal_id: str | None = None, company_id: str | None = None,
           before_queue: dict[str, Any] | None = None,
           stored: list[tuple[str, str]] | None = None, **fields: Any) -> Target:  # fmt: skip
    """stored: collects the HubSpot ids (deal, company) the relay would store."""
    account = Account(
        id=ACCOUNT_ID, name="Brandt Spedition GmbH", domain="brandt-spedition.example",
        hubspot_company_id=company_id,
    )  # fmt: skip
    deal = Deal(
        id=DEAL_ID, account_id=ACCOUNT_ID, name="Brandt - ISO27001", stage="discovery",
        frameworks=[], competitors=[], hubspot_deal_id=deal_id, **fields,
    )  # fmt: skip

    async def store_ids(hubspot_deal_id: str, hubspot_company_id: str) -> None:
        if stored is not None:
            stored.append((hubspot_deal_id, hubspot_company_id))

    return Target(deal, account, SAID_AT, store_ids, before_queue or {})


def set_event(field: str, old: Any, new: Any) -> dict[str, Any]:
    return {"deal_id": str(DEAL_ID), "field": field, "old": old, "value": new}


async def test_first_delivery_creates_company_deal_and_association() -> None:
    crm = FakeCrm()
    stored: list[tuple[str, str]] = []
    result = await deliver(crm, "upsert_deal", {"deal_id": str(DEAL_ID)}, target(stored=stored))
    deal_id, props = crm.deal_for(DEAL_ID)
    [company_id] = crm.companies
    assert (result.outcome, result.hubspot_deal_id) == ("ok", deal_id)
    assert stored == [(deal_id, company_id)]
    assert props["dealstage"] == "appointmentscheduled"
    assert crm.associations == {(deal_id, company_id)}


async def test_a_linked_deal_is_not_created_again() -> None:
    crm = FakeCrm()
    result = await deliver(crm, "upsert_deal", {"deal_id": str(DEAL_ID)},
                           target(deal_id="77", company_id="55"))  # fmt: skip
    assert result.hubspot_deal_id == "77"
    assert crm.writes == []


async def test_a_new_deals_ids_are_stored_even_if_its_first_write_fails_for_good() -> None:
    crm = FakeCrm()
    crm.fail("update_deal", CrmPermanentError("400 VALIDATION_ERROR", status=400))
    stored: list[tuple[str, str]] = []
    t = target(next_step="x", before_queue={"next_step": None}, stored=stored)
    with pytest.raises(CrmPermanentError, match="VALIDATION_ERROR"):
        await deliver(crm, "set_deal_property", set_event("next_step", None, "x"), t)
    [company_id] = crm.companies
    assert stored == [(crm.deal_for(DEAL_ID)[0], company_id)]


async def test_a_repeated_creation_links_what_exists_without_touching_it() -> None:
    # The first attempt created both records and wrote "B", then died before storing the ids.
    # Meanwhile someone filled in the champion and corrected the company name.
    crm = FakeCrm()
    crm.companies["55"] = {ACCOUNT_ID_PROPERTY: str(ACCOUNT_ID), "name": "Brandt SE"}
    crm.deals["77"] = {
        DEAL_ID_PROPERTY: str(DEAL_ID),
        "hs_next_step": "B",
        "dealpilot_champion": "Petra Brandt",
    }
    stored: list[tuple[str, str]] = []
    t = target(next_step="B", champion="Katrin Vogel", before_queue={"next_step": "A"},
               stored=stored)  # fmt: skip
    result = await deliver(crm, "set_deal_property", set_event("next_step", "A", "B"), t)

    assert stored == [("77", "55")]
    assert result.detail == {"field": "next_step", "created": False, "already_applied": True}
    assert crm.writes == []  # next_step wasn't reset to "A", the person's edits are intact
    assert crm.associations == {("77", "55")}  # the first attempt may have died before this


async def test_a_new_deal_gets_its_values_from_before_the_queued_changes() -> None:
    # next_step went None -> "B" -> "C" in DealPilot; both changes are still in the outbox.
    crm = FakeCrm()
    t = target(next_step="C", before_queue={"next_step": None})
    first = await deliver(crm, "set_deal_property", set_event("next_step", None, "B"), t)
    deal_id, props = crm.deal_for(DEAL_ID)
    assert first.detail == {"field": "next_step", "created": True, "written": True}
    assert props["hs_next_step"] == "B"  # created empty, then the first change applied

    linked = target(deal_id=deal_id, next_step="C")
    await deliver(crm, "set_deal_property", set_event("next_step", "B", "C"), linked)
    assert props["hs_next_step"] == "C"
    assert [w[2] for w in crm.writes if w[0] == "update_deal"] == [
        {"hs_next_step": "B"},
        {"hs_next_step": "C"},
    ]


async def test_writes_when_hubspot_holds_the_expected_value() -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "dealpilot_budget_max_eur": ""}
    result = await deliver(crm, "set_deal_property", set_event("budget_max_eur", None, 30000),
                           target(deal_id="77", company_id="55"))  # fmt: skip
    assert result.outcome == "ok"
    assert crm.deals["77"]["dealpilot_budget_max_eur"] == "30000"
    assert crm.reads == 2  # the value, then who set it


async def test_a_relay_whose_lease_ran_out_writes_nothing() -> None:
    # It stalled after claiming the event; another relay may have delivered newer ones since.
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID)}
    linked = replace(target(deal_id="77", company_id="55"), still_ours=lambda: False)
    with pytest.raises(CrmTransientError, match="lease ran out"):
        await deliver(crm, "set_deal_property", set_event("next_step", None, "x"), linked)
    assert crm.writes == []


async def test_a_redelivery_writes_nothing() -> None:
    # The first attempt's PATCH reached HubSpot, but the relay died before recording it.
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "dealpilot_frameworks": "iso27001;soc2"}
    result = await deliver(
        crm,
        "set_deal_property",
        set_event("frameworks", ["iso27001"], ["iso27001", "soc2"]),
        target(deal_id="77", company_id="55"),
    )
    assert result.detail["already_applied"] is True
    assert crm.writes == []
    assert crm.reads == 1  # nothing to write, so nobody asks who set it


@pytest.mark.parametrize(
    ("hubspot_value", "why"),
    [("Waiting for legal", "a person edited it"), ("", "a person cleared it")],
)
async def test_a_value_changed_in_hubspot_is_not_overwritten(hubspot_value: str, why: str) -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "hs_next_step": hubspot_value}
    result = await deliver(
        crm,
        "set_deal_property",
        set_event("next_step", "Intro call", "Send proposal"),
        target(deal_id="77", company_id="55"),
    )
    assert result.outcome == "conflict", why
    assert result.detail["hubspot"] == hubspot_value
    assert crm.writes == []


@pytest.mark.parametrize(
    ("by", "minutes_after_call", "outcome"),
    [
        ("userId:1", 5, "conflict"),  # a person typed it, or changed the field and put it back
        ("userId:1", -5, "ok"),  # the call is newer than their value
        (str(HUBSPOT_APP), 5, "ok"),  # our own previous change to this field, just delivered
    ],
)
async def test_the_expected_value_is_not_overwritten_if_a_person_set_it_since(
    by: str, minutes_after_call: int, outcome: str
) -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID)}
    at = SAID_AT + timedelta(minutes=minutes_after_call)
    crm.edit("77", "hs_next_step", "Intro call", at=at, by=by)
    result = await deliver(
        crm,
        "set_deal_property",
        set_event("next_step", "Intro call", "Send proposal"),
        target(deal_id="77", company_id="55"),
    )
    assert result.outcome == outcome
    left = "Intro call" if outcome == "conflict" else "Send proposal"
    assert crm.deals["77"]["hs_next_step"] == left


async def test_a_persons_edit_counts_even_below_a_newer_write_of_ours() -> None:
    # A newer approval went on top of their edit; this change comes from a call before it.
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID)}
    edited, approved = SAID_AT + timedelta(minutes=5), SAID_AT + timedelta(minutes=6)
    crm.edit("77", "hs_next_step", "Waiting for legal", at=edited)
    crm.edit("77", "hs_next_step", "Intro call", at=approved, by=str(HUBSPOT_APP))
    change = set_event("next_step", "Intro call", "Send proposal")
    result = await deliver(crm, "set_deal_property", change, target(deal_id="77"))
    assert (result.outcome, crm.writes) == ("conflict", [])


async def test_a_value_that_changes_between_the_two_reads_is_read_again() -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "hs_next_step": "Intro call"}

    async def a_workflow_sets_it() -> None:
        crm.edit("77", "hs_next_step", "Waiting for legal", by="enrollmentId:1")

    crm.meanwhile("get_deal", a_workflow_sets_it)
    change = set_event("next_step", "Intro call", "Send proposal")
    result = await deliver(crm, "set_deal_property", change, target(deal_id="77"))
    assert (result.outcome, result.detail["hubspot"]) == ("conflict", "Waiting for legal")
    assert crm.writes == []


async def test_two_reads_that_keep_disagreeing_are_left_for_later() -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "hs_next_step": "Intro call"}

    async def out_of_date(deal_id: str, name: str) -> PropertyValue:
        return PropertyValue("An older value", SAID_AT, str(HUBSPOT_APP))

    crm.get_deal_property = out_of_date  # type: ignore[method-assign]
    change = set_event("next_step", "Intro call", "Send proposal")
    with pytest.raises(CrmTransientError, match="changed between two reads"):
        await deliver(crm, "set_deal_property", change, target(deal_id="77"))
    assert crm.writes == []


async def test_a_value_dealpilot_cannot_read_is_a_conflict() -> None:
    crm = FakeCrm()
    crm.deals["77"] = {DEAL_ID_PROPERTY: str(DEAL_ID), "dealstage": "12345678"}  # other pipeline
    result = await deliver(crm, "set_deal_property", set_event("stage", "discovery", "demo"),
                           target(deal_id="77", company_id="55"))  # fmt: skip
    assert result.outcome == "conflict"


async def test_a_deal_deleted_in_hubspot_is_not_recreated() -> None:
    crm = FakeCrm()  # HubSpot has no deal 77 any more
    with pytest.raises(CrmPermanentError, match="no longer exists"):
        await deliver(crm, "set_deal_property", set_event("next_step", None, "x"),
                      target(deal_id="77", company_id="55"))  # fmt: skip
    assert crm.deals == {}
