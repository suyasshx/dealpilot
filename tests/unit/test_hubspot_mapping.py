import uuid

import pytest

from dealpilot.changes.fields import FIELDS
from dealpilot.db.models import DEAL_STAGES, Account, Deal
from dealpilot.hubspot.mapping import (
    ACCOUNT_ID_PROPERTY,
    COMPANY_PROPERTY_DEFS,
    DEAL_FIELDS,
    DEAL_ID_PROPERTY,
    DEAL_PROPERTY_DEFS,
    FIELD_BY_PROPERTY,
    STAGE_IDS,
    company_properties,
    deal_properties,
    from_hubspot,
    same,
    to_hubspot,
)

# type -> fieldTypes HubSpot accepts for it (Properties API guide, "Types" table).
VALID_FIELD_TYPES = {
    "string": {"text", "textarea"},
    "number": {"number"},
    "date": {"date"},
    "enumeration": {"checkbox", "select", "radio", "booleancheckbox"},
}


def test_every_proposable_field_has_a_hubspot_property() -> None:
    # Adding a field to changes/fields.py without deciding where it goes in HubSpot fails here.
    assert set(DEAL_FIELDS) == set(FIELDS)
    assert len(FIELD_BY_PROPERTY) == len(DEAL_FIELDS)  # no two fields share a property


@pytest.mark.parametrize(
    ("field", "value", "written"),
    [
        ("stage", "demo", "qualifiedtobuy"),
        ("frameworks", ["iso27001", "gdpr"], "gdpr;iso27001"),  # no leading ";" (= append)
        ("competitors", ["Vanta", "Certivo"], "Certivo; Vanta"),
        ("budget_max_eur", 30000, "30000"),
        ("amount_cents", 26_500_05, "26500.05"),
        ("compelling_event_date", "2027-06-30", "2027-06-30"),
        ("next_step", "Send ISO 27001 proposal", "Send ISO 27001 proposal"),
        ("champion", None, ""),  # "" clears a HubSpot property
        ("frameworks", [], ""),
    ],
)
def test_round_trip(field: str, value: object, written: str) -> None:
    assert to_hubspot(field, value) == written
    expected = sorted(value) if isinstance(value, list) else value
    assert from_hubspot(field, written) == expected


def test_stages_map_by_position_so_forward_means_the_same() -> None:
    assert list(STAGE_IDS) == list(DEAL_STAGES)
    assert len(set(STAGE_IDS.values())) == len(STAGE_IDS)


def test_a_semicolon_inside_a_competitor_name_does_not_split_it() -> None:
    written = to_hubspot("competitors", ["Acme; Inc", "Vanta"])
    back = from_hubspot("competitors", written)
    assert back == ["Acme, Inc", "Vanta"]
    assert same("competitors", back, ["Acme; Inc", "Vanta"])  # our own write, not an edit


@pytest.mark.parametrize(
    ("field", "raw", "expected"),
    [
        ("budget_min_eur", "25000.0", 25000),  # number properties may come back with ".0"
        ("amount_cents", "26500", 26_500_00),  # euros in HubSpot, cents here
        ("amount_cents", "26500.5", 26_500_50),
        ("compelling_event_date", "2027-06-30T00:00:00Z", "2027-06-30"),
        ("compelling_event_date", "1430438400000", "2015-05-01"),  # epoch ms, midnight UTC
        ("frameworks", "soc2; iso27001", ["iso27001", "soc2"]),
        ("competitors", None, []),
        ("metrics", "  ", None),
    ],
)
def test_reading_tolerates_equivalent_forms(field: str, raw: str | None, expected: object) -> None:
    assert from_hubspot(field, raw) == expected


@pytest.mark.parametrize(
    ("field", "raw", "reason"),
    [
        ("frameworks", "iso27001;pci_dss", "unknown frameworks"),
        ("stage", "1234567", "default pipeline"),
        ("budget_max_eur", "30000.50", "whole"),
        ("budget_max_eur", "-5", "whole"),
        ("budget_max_eur", "thirty k", "not a number"),
        ("next_step_date", "2027-06-30T09:15:00Z", "midnight"),
        ("next_step_date", "next week", "not a date"),
    ],
)
def test_values_dealpilot_cannot_hold_are_refused(field: str, raw: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        from_hubspot(field, raw)


def test_same_ignores_whitespace_and_empty_sets() -> None:
    assert same("next_step", "Send  the\nproposal", "Send the proposal")
    assert not same("next_step", "Send the proposal", "send the proposal")
    assert same("competitors", None, [])
    assert same("frameworks", ["soc2", "gdpr"], ["gdpr", "soc2"])
    assert not same("budget_max_eur", 30000, None)


def test_deal_properties_for_creation() -> None:
    deal = Deal(
        id=uuid.UUID(int=7),
        name="Brandt Spedition GmbH - ISO27001",
        stage="demo",
        amount_cents=2_400_050,
        frameworks=["iso27001"],
        competitors=[],
        next_step="Intro call",
    )
    assert deal_properties(deal) == {
        DEAL_ID_PROPERTY: str(uuid.UUID(int=7)),
        "dealname": "Brandt Spedition GmbH - ISO27001",
        "pipeline": "default",
        "dealstage": "qualifiedtobuy",
        "amount": "24000.50",
        "dealpilot_frameworks": "iso27001",
        "hs_next_step": "Intro call",
    }  # empty fields are left out, not sent as ""


def test_company_properties() -> None:
    account = Account(
        id=uuid.UUID(int=3), name="Brandt Spedition GmbH", domain="brandt-spedition.example",
        country="DE", employee_count=140,
    )  # fmt: skip
    assert company_properties(account) == {
        ACCOUNT_ID_PROPERTY: str(uuid.UUID(int=3)),
        "name": "Brandt Spedition GmbH",
        "domain": "brandt-spedition.example",
        "country": "DE",
        "numberofemployees": "140",
    }


def test_custom_property_definitions_are_valid_for_hubspot() -> None:
    defs = DEAL_PROPERTY_DEFS + COMPANY_PROPERTY_DEFS
    assert len({d.name for d in defs}) == len(defs)
    for d in defs:
        body = d.body()
        assert body["groupName"] == "dealpilot"
        assert body["fieldType"] in VALID_FIELD_TYPES[body["type"]], d.name
        assert d.name.islower()
        assert d.name.startswith("dealpilot_")
    unique = {d.name for d in defs if d.unique}
    assert unique == {DEAL_ID_PROPERTY, ACCOUNT_ID_PROPERTY}  # the upsert keys

    frameworks = next(d for d in DEAL_PROPERTY_DEFS if d.name == "dealpilot_frameworks").body()
    assert [o["value"] for o in frameworks["options"]] == ["iso27001", "soc2", "tisax", "gdpr"]
    assert [o["displayOrder"] for o in frameworks["options"]] == [0, 1, 2, 3]
