import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from dealpilot.hubspot.client import (
    CallRecord,
    CrmPermanentError,
    CrmRateLimited,
    CrmTransientError,
    HttpHubSpotClient,
    PropertyValue,
    build_crm_client,
    crm_calls,
    retry_after_seconds,
)
from tests.conftest import make_settings

API = "https://api.hubapi.com"
DEAL = f"{API}/crm/objects/2026-09/0-3"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def client(clock: Clock | None = None) -> HttpHubSpotClient:
    return HttpHubSpotClient("pat-test", clock=clock or Clock())


def error(status: int, **body: object) -> httpx.Response:
    return httpx.Response(status, json={"status": "error", "correlationId": "corr-1", **body})


# --- requests ---------------------------------------------------------------------------


@respx.mock
async def test_get_deal_asks_for_named_properties_with_the_token() -> None:
    route = respx.get(f"{DEAL}/123").mock(
        return_value=httpx.Response(200, json={"id": "123", "properties": {"dealstage": "x"}})
    )
    record = await client().get_deal("123", ["dealstage", "hs_next_step"])
    assert record is not None
    assert (record.id, record.properties) == ("123", {"dealstage": "x"})
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer pat-test"
    assert request.url.params["properties"] == "dealstage,hs_next_step"


@respx.mock
async def test_a_missing_deal_is_none_not_an_error() -> None:
    respx.get(f"{DEAL}/404404").mock(return_value=error(404, category="OBJECT_NOT_FOUND"))
    assert await client().get_deal("404404", ["dealstage"]) is None


@respx.mock
async def test_update_deal_patches_properties() -> None:
    route = respx.patch(f"{DEAL}/123").mock(
        return_value=httpx.Response(200, json={"id": "123", "properties": {}})
    )
    await client().update_deal("123", {"hs_next_step": "Send proposal"})
    assert json.loads(route.calls.last.request.content) == {
        "properties": {"hs_next_step": "Send proposal"}
    }


@respx.mock
async def test_a_property_comes_with_when_it_was_last_set_and_by_whom() -> None:
    history = [
        {"value": "B", "timestamp": "2026-12-15T18:24:31Z", "sourceId": "67139988"},
        {"value": "A", "timestamp": "2026-12-15T18:24:31.350Z", "sourceId": "userId:1"},
    ]
    cleared = {"id": "123", "properties": {"x": ""}, "propertiesWithHistory": {"x": history}}
    no_value = {"id": "123", "properties": {}, "propertiesWithHistory": {"x": history}}
    unset = {"id": "123", "properties": {"x": None}, "propertiesWithHistory": {"x": []}}
    route = respx.get(f"{DEAL}/123").mock(
        side_effect=[
            httpx.Response(200, json=cleared),
            httpx.Response(200, json=no_value),
            httpx.Response(200, json=unset),
            error(404, category="OBJECT_NOT_FOUND"),
        ]
    )
    when = datetime(2026, 12, 15, 18, 24, 31, 350_000, tzinfo=UTC)
    # The property's own value counts, even if the history isn't up to date yet...
    assert await client().get_deal_property("123", "x") == PropertyValue("", when, "userId:1")
    # ...but a value HubSpot leaves out isn't a cleared one: then the history has it.
    assert await client().get_deal_property("123", "x") == PropertyValue("A", when, "userId:1")
    asked = route.calls.last.request.url.params  # one request for the value and its history
    assert (asked["properties"], asked["propertiesWithHistory"]) == ("x", "x")
    never_set = PropertyValue(None, None, None)
    assert await client().get_deal_property("123", "x") == never_set
    assert await client().get_deal_property("123", "x") is None  # no such deal


@respx.mock
async def test_finding_records_by_their_dealpilot_id() -> None:
    deal = respx.get(f"{DEAL}/d-uuid").mock(
        return_value=httpx.Response(200, json={"id": "987", "properties": {}})
    )
    company = respx.get(f"{API}/crm/objects/2026-09/companies/a-uuid").mock(
        return_value=error(404, category="OBJECT_NOT_FOUND")
    )
    found = await client().find_deal("d-uuid")
    assert found is not None
    assert found.id == "987"
    assert deal.calls.last.request.url.params["idProperty"] == "dealpilot_deal_id"
    assert await client().find_company("a-uuid") is None
    assert company.calls.last.request.url.params["idProperty"] == "dealpilot_account_id"


@respx.mock
async def test_upsert_deal_uses_the_unique_dealpilot_id() -> None:
    route = respx.post(f"{DEAL}/batch/upsert").mock(
        return_value=httpx.Response(
            200, json={"status": "COMPLETE", "results": [{"id": "987", "new": False}]}
        )
    )
    record = await client().upsert_deal("d-uuid", {"dealname": "Brandt"})
    assert (record.id, record.new) == ("987", False)  # found, not created twice
    assert json.loads(route.calls.last.request.content) == {
        "inputs": [
            {
                "id": "d-uuid",
                "idProperty": "dealpilot_deal_id",
                "properties": {"dealname": "Brandt"},
            }
        ]
    }


@respx.mock
async def test_upsert_company_and_association_paths() -> None:
    company = respx.post(f"{API}/crm/objects/2026-09/companies/batch/upsert").mock(
        return_value=httpx.Response(200, json={"results": [{"id": "55", "new": True}]})
    )
    association = respx.put(
        f"{API}/crm/objects/2026-09/deal/987/associations/default/company/55"
    ).mock(return_value=httpx.Response(200, json={"status": "COMPLETE", "results": []}))
    c = client()
    record = await c.upsert_company("a-uuid", {"name": "Brandt"})
    await c.associate_deal_with_company("987", record.id)
    body = json.loads(company.calls.last.request.content)
    assert body["inputs"][0]["idProperty"] == "dealpilot_account_id"
    assert association.called


@respx.mock
async def test_a_failed_input_in_a_multi_status_upsert_is_permanent() -> None:
    respx.post(f"{DEAL}/batch/upsert").mock(
        return_value=httpx.Response(
            207,
            json={
                "results": [],
                "numErrors": 1,
                "errors": [{"category": "VALIDATION_ERROR", "message": "bad dealstage"}],
            },
        )
    )
    with pytest.raises(CrmPermanentError, match="bad dealstage"):
        await client().upsert_deal("d-uuid", {"dealstage": "nope"})


# --- errors -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "kind"),
    [
        (error(503, message="unavailable"), CrmTransientError),
        (error(502, message="processing limits"), CrmTransientError),
        (
            error(400, category="VALIDATION_ERROR", message="Property values were not valid"),
            CrmPermanentError,
        ),
        (error(401, category="INVALID_AUTHENTICATION", message="expired"), CrmPermanentError),
        (
            error(403, category="MISSING_SCOPES", message="needs crm.objects.deals.write"),
            CrmPermanentError,
        ),
        (error(409, category="CONFLICT", message="duplicate"), CrmPermanentError),
    ],
)
@respx.mock
async def test_errors_are_classified_by_what_to_do(
    response: httpx.Response, kind: type[Exception]
) -> None:
    respx.patch(f"{DEAL}/123").mock(return_value=response)
    with pytest.raises(kind) as caught:
        await client().update_deal("123", {"hs_next_step": "x"})
    assert caught.value.correlation_id == "corr-1"  # type: ignore[attr-defined]
    assert caught.value.status == response.status_code  # type: ignore[attr-defined]


@respx.mock
async def test_locked_waits_at_least_two_seconds() -> None:
    respx.patch(f"{DEAL}/123").mock(return_value=error(423, message="locked"))
    with pytest.raises(CrmTransientError) as caught:
        await client().update_deal("123", {"hs_next_step": "x"})
    assert caught.value.min_delay == 2.0


@pytest.mark.parametrize(
    "exc", [httpx.ReadTimeout("slow"), httpx.ConnectError("refused")], ids=["timeout", "connect"]
)
@respx.mock
async def test_no_response_is_transient(exc: Exception) -> None:
    respx.patch(f"{DEAL}/123").mock(side_effect=exc)
    with pytest.raises(CrmTransientError):
        await client().update_deal("123", {"hs_next_step": "x"})


@respx.mock
async def test_a_429_pauses_every_call_until_retry_after_passes() -> None:
    clock = Clock()
    c = client(clock)
    route = respx.patch(f"{DEAL}/123").mock(
        side_effect=[
            httpx.Response(
                429,
                headers={"Retry-After": "7"},
                json={"errorType": "RATE_LIMIT", "policyName": "TEN_SECONDLY_ROLLING"},
            ),
            httpx.Response(200, json={"id": "123"}),
        ]
    )
    with pytest.raises(CrmRateLimited) as caught:
        await c.update_deal("123", {"hs_next_step": "x"})
    assert caught.value.retry_after == 7
    assert c.paused_for() == 7

    clock.now += 3
    with pytest.raises(CrmRateLimited) as again:  # no request spent while paused
        await c.update_deal("123", {"hs_next_step": "x"})
    assert again.value.retry_after == 4
    assert route.call_count == 1

    clock.now += 4
    await c.update_deal("123", {"hs_next_step": "x"})
    assert route.call_count == 2


@respx.mock
async def test_calls_are_recorded_for_the_sync_log() -> None:
    respx.get(f"{DEAL}/1").mock(return_value=httpx.Response(200, json={"id": "1"}))
    respx.patch(f"{DEAL}/1").mock(return_value=error(400, message="bad"))
    token = crm_calls.set([])
    try:
        c = client()
        await c.get_deal("1", ["dealstage"])
        with pytest.raises(CrmPermanentError):
            await c.update_deal("1", {"dealstage": "x"})
        calls = crm_calls.get()
    finally:
        crm_calls.reset(token)
    assert calls is not None
    assert [(c.method, c.status, c.correlation_id) for c in calls] == [
        ("GET", 200, None),
        ("PATCH", 400, "corr-1"),
    ]
    assert all(isinstance(c, CallRecord) and c.path.startswith("/crm/") for c in calls)


# --- Retry-After ------------------------------------------------------------------------

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({"Retry-After": "7"}, {}, 7.0),
        ({"Retry-After": "Tue, 15 Dec 2026 12:00:30 GMT"}, {}, 30.0),  # HTTP date
        ({"X-HubSpot-RateLimit-Interval-Milliseconds": "10000"}, {}, 10.0),  # the window
        ({}, {"policyName": "DAILY"}, 900.0),  # an hour, capped at max_wait
        ({}, {}, 10.0),  # nothing to go on
        ({"Retry-After": "0"}, {}, 1.0),  # never hammer
        ({"Retry-After": "86400000"}, {}, 900.0),  # a misread unit can't park us for days
        ({"Retry-After": "soon"}, {}, 10.0),
    ],
)
def test_retry_after(headers: dict[str, str], body: dict[str, str], expected: float) -> None:
    assert retry_after_seconds(headers, body, now=NOW, max_wait=900) == expected


def test_no_token_no_client() -> None:
    assert build_crm_client(make_settings()) is None
    assert build_crm_client(make_settings(hubspot_access_token="pat-x")) is not None
