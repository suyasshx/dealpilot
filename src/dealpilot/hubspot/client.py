"""The CRM boundary: what DealPilot needs from HubSpot, and the HTTP adapter that does it.

CrmClient is a Protocol, so the relay and the webhook processor run against an in-memory
fake in tests (tests/fakes.py FakeCrm); HttpHubSpotClient is the real one, over httpx.

Every HubSpot error is classified once, here, by what the caller should do about it:
  CrmRateLimited     429, 477      wait retry_after seconds; not the request's fault
  CrmTransientError  5xx, 423, timeouts, connection errors: retry with backoff
  CrmPermanentError  any other 4xx: the same request will fail again
"""

import email.utils
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from dealpilot.core.config import Settings
from dealpilot.hubspot.mapping import ACCOUNT_ID_PROPERTY, DEAL_ID_PROPERTY

log = logging.getLogger(__name__)

DEALS = "0-3"  # HubSpot's object type id for deals, as the 2026-09 object paths use it


@dataclass(frozen=True)
class CrmRecord:
    id: str  # HubSpot's record id
    properties: dict[str, str | None] = field(default_factory=dict)
    new: bool = False  # upserts: True if this call created the record


@dataclass(frozen=True)
class PropertyValue:
    """What a property holds now, when it was set, and by whom: "userId:123" for a person, or
    the id of the app that wrote it. All None if it never was set."""

    value: str | None
    changed_at: datetime | None
    source: str | None

    def set_by_a_person_after(self, moment: datetime) -> bool:
        return (
            (self.source or "").startswith("userId:")
            and self.changed_at is not None
            and self.changed_at > moment
        )


@dataclass(frozen=True)
class CallRecord:
    """One HTTP request, for the crm_sync_log row of the attempt that made it."""

    method: str
    path: str
    status: int | None  # None: no response (timeout, connection error)
    ms: int
    correlation_id: str | None = None


# Like correlation_id_var: the relay sets a fresh list before each delivery attempt, and
# every request made in that task appends to it. One sync-log row can then describe all the
# calls of the attempt, without passing a recorder through every function.
crm_calls: ContextVar[list[CallRecord] | None] = ContextVar("crm_calls", default=None)


def record_call(call: CallRecord) -> None:
    calls = crm_calls.get()
    if calls is not None:
        calls.append(call)


class CrmError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        category: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.category = category
        self.correlation_id = correlation_id


class CrmRateLimited(CrmError):
    def __init__(self, message: str, *, retry_after: float, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.retry_after = retry_after


class CrmTransientError(CrmError):
    def __init__(self, message: str, *, min_delay: float = 0.0, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.min_delay = min_delay  # e.g. 423 Locked: HubSpot asks for at least 2 s


class CrmPermanentError(CrmError):
    pass


class CrmClient(Protocol):
    """What the relay and the webhook processor need. Record ids are HubSpot's."""

    def paused_for(self) -> float:
        """Seconds until HubSpot may be called again after a 429 (0 when not paused)."""
        ...

    async def get_deal(self, deal_id: str, properties: Sequence[str]) -> CrmRecord | None:
        """None if HubSpot has no such deal (deleted or merged)."""
        ...

    async def get_deal_property(self, deal_id: str, name: str) -> PropertyValue | None:
        """One property: its value, when it was last set and by whom. None if HubSpot has no
        such deal."""
        ...

    async def update_deal(self, deal_id: str, properties: dict[str, str]) -> CrmRecord: ...

    async def find_deal(self, dealpilot_id: str) -> CrmRecord | None:
        """The deal whose dealpilot_deal_id is dealpilot_id, if HubSpot has one."""
        ...

    async def find_company(self, dealpilot_id: str) -> CrmRecord | None:
        """The company whose dealpilot_account_id is dealpilot_id, if HubSpot has one."""
        ...

    async def upsert_deal(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        """Create or update the deal whose dealpilot_deal_id is dealpilot_id."""
        ...

    async def upsert_company(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        """Create or update the company whose dealpilot_account_id is dealpilot_id."""
        ...

    async def associate_deal_with_company(self, deal_id: str, company_id: str) -> None: ...


def retry_after_seconds(
    headers: Mapping[str, str],
    body: Any,
    *,
    now: datetime | None = None,
    default: float = 10.0,
    max_wait: float = 900.0,
) -> float:
    """How long to wait after a 429 (or 477) before calling HubSpot again.

    1. Retry-After, in seconds or as an HTTP date (RFC 9110). HubSpot documents it in seconds
       for 477 and doesn't document it for 429s, so it may be absent.
    2. A daily-limit 429 (policyName "DAILY") waits an hour: the limit resets at midnight in
       the portal's time zone, which we don't know.
    3. The rate-limit window from X-HubSpot-RateLimit-Interval-Milliseconds (the burst limit
       is per 10 seconds).
    Clamped to [1 s, max_wait], so a misread unit can't park events for days.
    """
    wait: float | None = None
    raw = (headers.get("Retry-After") or "").strip()
    if raw:
        try:
            wait = float(raw)
        except ValueError:
            try:
                moment = email.utils.parsedate_to_datetime(raw)
            except (TypeError, ValueError):
                moment = None
            if moment is not None:
                wait = (moment - (now or datetime.now(UTC))).total_seconds()
    if wait is None and isinstance(body, dict) and body.get("policyName") == "DAILY":
        wait = 3600.0
    if wait is None:
        interval = headers.get("X-HubSpot-RateLimit-Interval-Milliseconds", "")
        wait = int(interval) / 1000 if interval.isdigit() else default
    return min(max(wait, 1.0), max_wait)


class HttpHubSpotClient:
    """HubSpot's CRM API (date-versioned paths, static access token)."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.hubapi.com",
        version: str = "2026-09",
        timeout: float = 10.0,
        max_retry_after: float = 900.0,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http or httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._v = version
        self._max_retry_after = max_retry_after
        self._clock = clock
        self._paused_until = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    def paused_for(self) -> float:
        return max(0.0, self._paused_until - self._clock())

    # --- CrmClient ------------------------------------------------------------------------

    async def get_deal(self, deal_id: str, properties: Sequence[str]) -> CrmRecord | None:
        data = await self._request(
            "GET",
            f"/crm/objects/{self._v}/{DEALS}/{deal_id}",
            params={"properties": ",".join(properties)},
            allow_404=True,
        )
        return None if data is None else _record(data)

    async def get_deal_property(self, deal_id: str, name: str) -> PropertyValue | None:
        data = await self._request(
            "GET",
            f"/crm/objects/{self._v}/{DEALS}/{deal_id}",
            # The value itself, and its history for when it was set and by whom. The history has
            # the value too, but HubSpot doesn't say that it is updated at the same moment.
            params={"properties": name, "propertiesWithHistory": name},
            allow_404=True,
        )
        if data is None:
            return None
        properties = data.get("properties") or {}
        history = (data.get("propertiesWithHistory") or {}).get(name) or []
        if not history:
            return PropertyValue(properties.get(name), None, None)
        last = max(history, key=lambda h: datetime.fromisoformat(h["timestamp"]))
        return PropertyValue(
            properties.get(name, last.get("value")),
            datetime.fromisoformat(last["timestamp"]),
            last.get("sourceId"),
        )

    async def update_deal(self, deal_id: str, properties: dict[str, str]) -> CrmRecord:
        data = await self._request(
            "PATCH", f"/crm/objects/{self._v}/{DEALS}/{deal_id}", json={"properties": properties}
        )
        return _record(data)

    async def find_deal(self, dealpilot_id: str) -> CrmRecord | None:
        return await self._find(DEALS, DEAL_ID_PROPERTY, dealpilot_id)

    async def find_company(self, dealpilot_id: str) -> CrmRecord | None:
        return await self._find("companies", ACCOUNT_ID_PROPERTY, dealpilot_id)

    async def upsert_deal(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        return await self._upsert(DEALS, DEAL_ID_PROPERTY, dealpilot_id, properties)

    async def upsert_company(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        return await self._upsert("companies", ACCOUNT_ID_PROPERTY, dealpilot_id, properties)

    async def associate_deal_with_company(self, deal_id: str, company_id: str) -> None:
        # The default (unlabeled) association; PUT, so making it twice is harmless.
        await self._request(
            "PUT",
            f"/crm/objects/{self._v}/deal/{deal_id}/associations/default/company/{company_id}",
        )

    # --- setup (`dealpilot hubspot setup`) --------------------------------------------------

    async def get_currency(self) -> str | None:
        """The portal's company currency, such as "EUR": what a deal's amount is in."""
        data = await self._request("GET", f"/account-info/{self._v}/details")
        currency: str | None = data.get("companyCurrency")
        return currency

    async def get_property(self, object_type: str, name: str) -> dict[str, Any] | None:
        data: dict[str, Any] | None = await self._request(
            "GET", f"/crm/properties/{self._v}/{object_type}/{name}", allow_404=True
        )
        return data

    async def create_property(self, object_type: str, body: dict[str, Any]) -> None:
        await self._request("POST", f"/crm/properties/{self._v}/{object_type}", json=body)

    async def update_property(self, object_type: str, name: str, body: dict[str, Any]) -> None:
        await self._request("PATCH", f"/crm/properties/{self._v}/{object_type}/{name}", json=body)

    async def get_property_group(self, object_type: str, name: str) -> dict[str, Any] | None:
        data: dict[str, Any] | None = await self._request(
            "GET", f"/crm/properties/{self._v}/{object_type}/groups/{name}", allow_404=True
        )
        return data

    async def create_property_group(self, object_type: str, body: dict[str, Any]) -> None:
        await self._request("POST", f"/crm/properties/{self._v}/{object_type}/groups", json=body)

    async def get_pipelines(self, object_type: str) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/crm/pipelines/{self._v}/{object_type}")
        results: list[dict[str, Any]] = data.get("results", [])
        return results

    # --- plumbing ---------------------------------------------------------------------------

    async def _find(self, object_type: str, id_property: str, value: str) -> CrmRecord | None:
        data = await self._request(
            "GET",
            f"/crm/objects/{self._v}/{object_type}/{value}",
            params={"idProperty": id_property},
            allow_404=True,
        )
        return None if data is None else _record(data)

    async def _upsert(
        self, object_type: str, id_property: str, value: str, properties: dict[str, str]
    ) -> CrmRecord:
        # Upsert by a unique-value property: if an earlier attempt created the record and
        # then failed before we stored its id, this updates that record instead of creating
        # a second one.
        data = await self._request(
            "POST",
            f"/crm/objects/{self._v}/{object_type}/batch/upsert",
            json={"inputs": [{"id": value, "idProperty": id_property, "properties": properties}]},
        )
        if data.get("numErrors") or not data.get("results"):
            # 207 Multi-Status: the batch call worked, our one input didn't.
            error = (data.get("errors") or [{}])[0]
            raise CrmPermanentError(
                f"upsert {object_type}: {error.get('category')}: {error.get('message')}",
                status=207,
                category=error.get("category"),
            )
        result = data["results"][0]
        return CrmRecord(
            id=str(result["id"]),
            properties=result.get("properties") or {},
            new=bool(result.get("new")),
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        allow_404: bool = False,
    ) -> Any:
        wait = self.paused_for()
        if wait > 0:
            # HubSpot told us to back off; don't spend a request to hear it again.
            raise CrmRateLimited(f"{method} {path}: paused after a 429", retry_after=wait)
        started = time.perf_counter()

        def ms() -> int:
            return round((time.perf_counter() - started) * 1000)

        try:
            response = await self._http.request(
                method, path, json=json, params=params, headers=self._headers
            )
        except httpx.TimeoutException as exc:
            record_call(CallRecord(method, path, None, ms()))
            raise CrmTransientError(f"{method} {path}: timed out") from exc
        except httpx.TransportError as exc:  # connection refused, reset, DNS...
            record_call(CallRecord(method, path, None, ms()))
            raise CrmTransientError(f"{method} {path}: {type(exc).__name__}") from exc

        body = _json(response)
        correlation_id = body.get("correlationId") if isinstance(body, dict) else None
        record_call(CallRecord(method, path, response.status_code, ms(), correlation_id))
        if response.is_success:
            return body if body is not None else {}
        if response.status_code == 404 and allow_404:
            return None
        raise self._error(method, path, response, body)

    def _error(self, method: str, path: str, response: httpx.Response, body: Any) -> CrmError:
        status = response.status_code
        info = body if isinstance(body, dict) else {}
        category = info.get("category") or info.get("errorType")
        detail = str(info.get("message") or response.text[:300])
        label = f"{status} {category}" if category else str(status)
        message = f"{method} {path} -> {label}: {detail}"
        kw: dict[str, Any] = {
            "status": status,
            "category": category,
            "correlation_id": info.get("correlationId"),
        }
        if status in (429, 477):
            retry_after = retry_after_seconds(
                response.headers, info, max_wait=self._max_retry_after
            )
            # Every caller in this process waits, not only the one that got the 429.
            self._paused_until = max(self._paused_until, self._clock() + retry_after)
            log.warning(
                "HubSpot rate limit",
                extra={
                    "retry_after_s": retry_after,
                    "status": status,
                    "category": category,
                    "hubspot_correlation_id": kw["correlation_id"],
                },
            )
            return CrmRateLimited(message, retry_after=retry_after, **kw)
        if status == 423:
            return CrmTransientError(message, min_delay=2.0, **kw)
        if status >= 500:
            return CrmTransientError(message, **kw)
        return CrmPermanentError(message, **kw)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json() if response.content else None
    except ValueError:
        return None


def _record(data: dict[str, Any]) -> CrmRecord:
    return CrmRecord(id=str(data["id"]), properties=data.get("properties") or {})


def build_crm_client(settings: Settings) -> HttpHubSpotClient | None:
    """None without an access token: the relay then stays off and events wait."""
    if settings.hubspot_access_token is None:
        return None
    return HttpHubSpotClient(
        settings.hubspot_access_token.get_secret_value(),
        base_url=settings.hubspot_api_base_url,
        version=settings.hubspot_api_version,
        timeout=settings.hubspot_timeout_seconds,
        max_retry_after=settings.hubspot_max_retry_after_seconds,
    )
