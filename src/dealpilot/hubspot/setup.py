"""`dealpilot hubspot setup`: make the HubSpot portal ready for DealPilot. Safe to run again.

Creates what is missing: the "DealPilot" property group and the custom properties on deals
and companies (hubspot/mapping.py), and missing options of the frameworks property. Checks,
but never changes, what it shouldn't touch: the standard properties we write, and the
default pipeline's stage ids that stages map to. A property that exists with the wrong type,
or without the unique flag an upsert key needs, is reported for a person to fix (HubSpot
doesn't allow changing either in place).
"""

from dataclasses import dataclass, field
from typing import Any

from dealpilot.hubspot.client import HttpHubSpotClient
from dealpilot.hubspot.mapping import (
    COMPANY_PROPERTY_DEFS,
    DEAL_PROPERTY_DEFS,
    GROUP,
    GROUP_LABEL,
    PIPELINE,
    STAGE_IDS,
    STANDARD_COMPANY_PROPERTIES,
    STANDARD_DEAL_PROPERTIES,
    PropertyDef,
)


@dataclass
class SetupReport:
    changed: list[str] = field(default_factory=list)  # what this run created or updated
    ok: list[str] = field(default_factory=list)  # already right
    problems: list[str] = field(default_factory=list)  # need a person


async def run_setup(client: HttpHubSpotClient) -> SetupReport:
    report = SetupReport()
    for object_type, defs, standard in (
        ("deals", DEAL_PROPERTY_DEFS, STANDARD_DEAL_PROPERTIES),
        ("companies", COMPANY_PROPERTY_DEFS, STANDARD_COMPANY_PROPERTIES),
    ):
        if await client.get_property_group(object_type, GROUP) is None:
            await client.create_property_group(
                object_type, {"name": GROUP, "label": GROUP_LABEL, "displayOrder": -1}
            )
            report.changed.append(f"{object_type}: created property group {GROUP}")
        for definition in defs:
            await _ensure_property(client, object_type, definition, report)
        for name in standard:
            if await client.get_property(object_type, name) is None:
                report.problems.append(f"{object_type}.{name}: standard property not found")
            else:
                report.ok.append(f"{object_type}.{name}")
    await _check_pipeline(client, report)
    currency = await client.get_currency()
    if currency == "EUR":
        report.ok.append("currency EUR")
    else:
        report.problems.append(
            f"the portal's currency is {currency}, but DealPilot's amounts are euros: HubSpot will "
            f"show them as {currency}. Set the company currency to EUR in HubSpot's settings"
        )
    return report


async def _ensure_property(
    client: HttpHubSpotClient, object_type: str, definition: PropertyDef, report: SetupReport
) -> None:
    where = f"{object_type}.{definition.name}"
    existing = await client.get_property(object_type, definition.name)
    if existing is None:
        await client.create_property(object_type, definition.body())
        report.changed.append(f"{where}: created")
        return
    actual = (existing.get("type"), existing.get("fieldType"))
    if actual != (definition.type, definition.field_type):
        report.problems.append(
            f"{where}: is {existing.get('type')}/{existing.get('fieldType')}, DealPilot needs "
            f"{definition.type}/{definition.field_type}; delete it in HubSpot and run setup again"
        )
        return
    if definition.unique and not existing.get("hasUniqueValue"):
        report.problems.append(
            f"{where}: exists without unique values, so it can't be an upsert key; "
            "delete it in HubSpot and run setup again"
        )
        return
    options: list[dict[str, Any]] = list(existing.get("options") or [])
    have = {o.get("value") for o in options}
    missing = [o for o in definition.body().get("options", []) if o["value"] not in have]
    if missing:
        await client.update_property(object_type, definition.name, {"options": options + missing})
        report.changed.append(f"{where}: added options {', '.join(o['value'] for o in missing)}")
        return
    report.ok.append(where)


async def _check_pipeline(client: HttpHubSpotClient, report: SetupReport) -> None:
    pipelines = await client.get_pipelines("deals")
    pipeline = next((p for p in pipelines if p.get("id") == PIPELINE), None)
    if pipeline is None:
        report.problems.append(f"no deal pipeline with id {PIPELINE!r}")
        return
    have = {stage.get("id") for stage in pipeline.get("stages", [])}
    missing = [stage for stage in STAGE_IDS.values() if stage not in have]
    if missing:
        report.problems.append(
            f"pipeline {PIPELINE!r} lacks stage ids {', '.join(missing)} "
            "(DealPilot's stages map to them: hubspot/mapping.py STAGE_IDS)"
        )
    else:
        report.ok.append(f"pipeline {PIPELINE!r}: all {len(STAGE_IDS)} stages")
