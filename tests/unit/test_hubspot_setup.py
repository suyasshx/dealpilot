"""`dealpilot hubspot setup` against a small stateful fake portal (respx)."""

import json
import re
from typing import Any

import httpx
import pytest
import respx

from dealpilot.hubspot.client import HttpHubSpotClient
from dealpilot.hubspot.mapping import COMPANY_PROPERTY_DEFS, DEAL_PROPERTY_DEFS, STAGE_IDS
from dealpilot.hubspot.setup import run_setup

API = "https://api.hubapi.com/crm"
STANDARD = {
    "deals": ["dealname", "pipeline", "dealstage", "amount", "hs_next_step"],
    "companies": ["name", "domain", "country", "numberofemployees"],
}


class Portal:
    """Property groups, properties and the default pipeline of a fresh HubSpot portal."""

    def __init__(self) -> None:
        self.groups: dict[str, set[str]] = {"deals": set(), "companies": set()}
        self.props: dict[str, dict[str, dict[str, Any]]] = {
            obj: {name: {"name": name, "type": "string", "fieldType": "text"} for name in names}
            for obj, names in STANDARD.items()
        }
        self.stages = list(STAGE_IDS.values())
        self.currency = "EUR"
        self.writes: list[str] = []

    def mount(self, mock: respx.MockRouter) -> None:
        props = re.compile(rf"{API}/properties/2026-09/(deals|companies)/(\w+)$")
        groups = re.compile(rf"{API}/properties/2026-09/(deals|companies)/groups/?(\w*)$")
        mock.route(url__regex=groups.pattern).mock(side_effect=self._groups)
        mock.route(url__regex=props.pattern).mock(side_effect=self._property)
        mock.post(url__regex=rf"{API}/properties/2026-09/(deals|companies)$").mock(
            side_effect=self._create
        )
        mock.get(f"{API}/pipelines/2026-09/deals").mock(side_effect=self._pipelines)
        mock.get("https://api.hubapi.com/account-info/2026-09/details").mock(
            side_effect=lambda _: httpx.Response(200, json={"companyCurrency": self.currency})
        )

    def _groups(self, request: httpx.Request) -> httpx.Response:
        obj, name = re.findall(r"/(deals|companies)/groups/?(\w*)$", str(request.url))[0]
        if request.method == "POST":
            self.groups[obj].add(json.loads(request.content)["name"])
            self.writes.append(f"group {obj}")
            return httpx.Response(201, json={})
        return httpx.Response(200 if name in self.groups[obj] else 404, json={"name": name})

    def _property(self, request: httpx.Request) -> httpx.Response:
        obj, name = re.findall(r"/(deals|companies)/(\w+)$", str(request.url))[0]
        if request.method == "PATCH":
            self.props[obj][name].update(json.loads(request.content))
            self.writes.append(f"patch {obj}.{name}")
            return httpx.Response(200, json=self.props[obj][name])
        found = self.props[obj].get(name)
        return httpx.Response(200, json=found) if found else httpx.Response(404, json={})

    def _create(self, request: httpx.Request) -> httpx.Response:
        obj = str(request.url).rsplit("/", 1)[1]
        body = json.loads(request.content)
        self.props[obj][body["name"]] = body
        self.writes.append(f"create {obj}.{body['name']}")
        return httpx.Response(201, json=body)

    def _pipelines(self, request: httpx.Request) -> httpx.Response:
        stages = [{"id": s, "label": s} for s in self.stages]
        return httpx.Response(200, json={"results": [{"id": "default", "stages": stages}]})


@pytest.fixture
def portal() -> Portal:
    return Portal()


async def run(portal: Portal) -> Any:
    with respx.mock(assert_all_called=False) as mock:
        portal.mount(mock)
        return await run_setup(HttpHubSpotClient("pat-test"))


async def test_a_fresh_portal_gets_everything_and_a_second_run_changes_nothing(
    portal: Portal,
) -> None:
    first = await run(portal)
    assert first.problems == []
    created = len(DEAL_PROPERTY_DEFS) + len(COMPANY_PROPERTY_DEFS)
    assert len(first.changed) == 2 + created  # two groups and every custom property
    assert portal.props["deals"]["dealpilot_deal_id"]["hasUniqueValue"] is True

    portal.writes.clear()
    second = await run(portal)
    assert (second.changed, second.problems, portal.writes) == ([], [], [])


async def test_a_missing_framework_option_is_added(portal: Portal) -> None:
    await run(portal)
    frameworks = portal.props["deals"]["dealpilot_frameworks"]
    frameworks["options"] = [o for o in frameworks["options"] if o["value"] != "tisax"]
    report = await run(portal)
    assert report.changed == ["deals.dealpilot_frameworks: added options tisax"]
    assert {o["value"] for o in frameworks["options"]} == {"iso27001", "soc2", "tisax", "gdpr"}


async def test_what_setup_must_not_change_is_reported(portal: Portal) -> None:
    portal.props["deals"]["dealpilot_budget_max_eur"] = {"type": "string", "fieldType": "text"}
    portal.props["companies"]["dealpilot_account_id"] = {
        "type": "string",
        "fieldType": "text",
        "hasUniqueValue": False,
    }
    del portal.props["deals"]["hs_next_step"]
    portal.stages.remove("contractsent")
    portal.currency = "USD"
    report = await run(portal)
    problems = "\n".join(report.problems)
    assert "dealpilot_budget_max_eur: is string/text, DealPilot needs number/number" in problems
    assert "dealpilot_account_id: exists without unique values" in problems
    assert "deals.hs_next_step: standard property not found" in problems
    assert "lacks stage ids contractsent" in problems
    assert "the portal's currency is USD, but DealPilot's amounts are euros" in problems
    assert "patch deals.dealpilot_budget_max_eur" not in portal.writes
