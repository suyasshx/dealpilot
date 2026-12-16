"""Test doubles. No test talks to the real Claude, Slack or HubSpot APIs."""

import copy
import itertools
import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, TypeVar

from dealpilot.agents.costs import TokenUsage, cost_usd, worst_case_cost_usd
from dealpilot.agents.llm import LlmRequest, LlmResponse
from dealpilot.hubspot.client import (
    CallRecord,
    CrmPermanentError,
    CrmRecord,
    PropertyValue,
    record_call,
)
from dealpilot.hubspot.mapping import ACCOUNT_ID_PROPERTY, DEAL_ID_PROPERTY
from tests.conftest import HUBSPOT_APP, REPO_ROOT

T = TypeVar("T")

BRANDT_INSIGHTS: dict[str, Any] = json.loads(
    (REPO_ROOT / "tests" / "data" / "brandt_insights.json").read_text(encoding="utf-8")
)


def brandt_insights() -> dict[str, Any]:
    return copy.deepcopy(BRANDT_INSIGHTS)


# A scripted reply: JSON text, a ready LlmResponse, or an exception to raise.
Reply = str | LlmResponse | Exception


def reply(
    text: str | None,
    *,
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5-5",
    usage: TokenUsage = TokenUsage(input_tokens=4_000, output_tokens=1_500),
    free: bool = False,
) -> LlmResponse:
    """A response as the adapter would return it: ~$0.046 at Opus 5.5 prices."""
    return LlmResponse(
        text=text,
        model=model,
        request_id="req_fake",
        stop_reason=stop_reason,
        usage=usage,
        cost_usd=Decimal(0) if free else cost_usd(model, usage),
        latency_ms=7,
    )


class FakeLlm:
    """Returns scripted replies in order (the last one repeats) and records requests."""

    def __init__(
        self,
        *replies: Reply | None,
        input_tokens: int = 4_000,
        max_input_tokens: int | None = None,
        free: bool = False,
    ) -> None:
        self._replies = list(replies) or [json.dumps(BRANDT_INSIGHTS)]
        self.input_tokens = input_tokens
        self.max_input_tokens = max_input_tokens  # like a local model's context window
        self.free = free  # like a local model: no cost, no price table
        self.requests: list[LlmRequest] = []
        self.counted: list[LlmRequest] = []

    def script(self, *replies: Reply) -> None:
        """Replace the scripted replies (the last one repeats)."""
        self._replies = list(replies)

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        # Priced like the Claude adapter, so budget tests use real list prices.
        if self.free:
            return Decimal(0)
        return worst_case_cost_usd(request.model, input_tokens, request.max_tokens)

    async def count_input_tokens(self, request: LlmRequest) -> int:
        self.counted.append(request)
        return self.input_tokens

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        item = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LlmResponse):
            return item
        return reply(item, model=request.model, free=self.free)


class FakeSlack:
    """Records what would be sent to Slack."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.views: list[dict[str, Any]] = []
        self.responses: list[str] = []

    async def post_message(
        self, channel: str, text: str, blocks: list[dict[str, Any]]
    ) -> tuple[str, str]:
        self.posts.append({"channel": channel, "text": text, "blocks": blocks})
        return f"D-{channel}", f"1700000000.{len(self.posts):06d}"

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> None:
        self.updates.append({"channel": channel, "ts": ts, "text": text, "blocks": blocks})

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> None:
        self.views.append(view)

    async def respond(self, response_url: str, text: str) -> None:
        self.responses.append(text)


class FakeCrm:
    """An in-memory HubSpot (CrmClient) with scriptable failures.

    Records are dicts of string properties keyed by HubSpot id. Upserts find a record by its
    unique dealpilot_* property, as HubSpot does. Failures are scripted per method:

        crm.fail("update_deal", CrmTransientError("503"))
        crm.fail("upsert_deal", CrmTransientError("timed out"), applied=True)

    applied=True makes the change and then raises: HubSpot did the work but our client never
    saw the answer (a timeout), the case at-least-once delivery has to survive.
    """

    def __init__(self) -> None:
        self.deals: dict[str, dict[str, str]] = {}
        self.companies: dict[str, dict[str, str]] = {}
        self.associations: set[tuple[str, str]] = set()
        self.writes: list[tuple[str, str, dict[str, str]]] = []  # (method, record id, props)
        self.reads = 0
        self.paused = 0.0
        self._last_set: dict[tuple[str, str], tuple[datetime, str]] = {}  # when, by whom
        self._person_at: dict[tuple[str, str], datetime] = {}  # when a person last did
        self._failures: list[tuple[str, Exception, bool]] = []
        self._meanwhile: dict[str, Callable[[], Awaitable[None]]] = {}
        self._ids = itertools.count(1001)

    # --- test controls ------------------------------------------------------------------

    def fail(self, method: str, error: Exception, *, applied: bool = False, times: int = 1) -> None:
        self._failures += [(method, error, applied)] * times

    def meanwhile(self, method: str, action: Callable[[], Awaitable[None]]) -> None:
        """Once, after HubSpot handled the next `method` call but before our code sees the
        answer, run `action`: something else getting in between."""
        self._meanwhile[method] = action

    def edit(
        self,
        deal_id: str,
        prop: str,
        value: str,
        *,
        at: datetime | None = None,
        by: str = "userId:864745280",
    ) -> None:
        """Someone editing the deal in HubSpot's UI."""
        self.deals[deal_id][prop] = value
        when = at or datetime.now(UTC)
        self._last_set[(deal_id, prop)] = (when, by)
        if by.startswith("userId:"):
            self._person_at[(deal_id, prop)] = when

    def deal_for(self, dealpilot_id: object) -> tuple[str, dict[str, str]]:
        [(deal_id, props)] = [
            (i, p) for i, p in self.deals.items() if p.get(DEAL_ID_PROPERTY) == str(dealpilot_id)
        ]
        return deal_id, props

    # --- CrmClient ----------------------------------------------------------------------

    def paused_for(self) -> float:
        return self.paused

    async def get_deal(self, deal_id: str, properties: Sequence[str]) -> CrmRecord | None:
        def read() -> CrmRecord | None:
            self.reads += 1
            if deal_id not in self.deals:
                return None
            return CrmRecord(deal_id, {p: self.deals[deal_id].get(p) for p in properties})

        answer = self._run("get_deal", "GET", read)
        await self._let_others_run("get_deal")
        return answer

    async def get_deal_property(self, deal_id: str, name: str) -> PropertyValue | None:
        def read() -> PropertyValue | None:
            self.reads += 1
            if deal_id not in self.deals:
                return None
            when, by = self._last_set.get((deal_id, name), (None, None))
            person_at = self._person_at.get((deal_id, name))
            return PropertyValue(self.deals[deal_id].get(name), when, by, person_at)

        answer = self._run("get_deal_property", "GET", read)
        await self._let_others_run("get_deal_property")
        return answer

    async def find_deal(self, dealpilot_id: str) -> CrmRecord | None:
        return self._run(
            "find_deal", "GET", lambda: self._find(self.deals, DEAL_ID_PROPERTY, dealpilot_id)
        )

    async def find_company(self, dealpilot_id: str) -> CrmRecord | None:
        return self._run(
            "find_company",
            "GET",
            lambda: self._find(self.companies, ACCOUNT_ID_PROPERTY, dealpilot_id),
        )

    async def update_deal(self, deal_id: str, properties: dict[str, str]) -> CrmRecord:
        def update() -> CrmRecord:
            if deal_id not in self.deals:
                raise CrmPermanentError(f"deal {deal_id} not found", status=404)
            self.deals[deal_id].update(properties)
            self._written_by_us(deal_id, properties)
            self.writes.append(("update_deal", deal_id, dict(properties)))
            return CrmRecord(deal_id, dict(self.deals[deal_id]))

        record = self._run("update_deal", "PATCH", update)
        await self._let_others_run("update_deal")
        return record

    async def upsert_deal(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        record = self._run(
            "upsert_deal",
            "POST",
            lambda: self._upsert(self.deals, DEAL_ID_PROPERTY, dealpilot_id, properties),
        )
        await self._let_others_run("upsert_deal")
        return record

    async def upsert_company(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        return self._run(
            "upsert_company",
            "POST",
            lambda: self._upsert(self.companies, ACCOUNT_ID_PROPERTY, dealpilot_id, properties),
        )

    async def associate_deal_with_company(self, deal_id: str, company_id: str) -> None:
        self._run("associate", "PUT", lambda: self.associations.add((deal_id, company_id)))

    # --- plumbing -----------------------------------------------------------------------

    def _written_by_us(self, record_id: str, props: Iterable[str]) -> None:
        for prop in props:
            self._last_set[(record_id, prop)] = (datetime.now(UTC), str(HUBSPOT_APP))

    async def _let_others_run(self, method: str) -> None:
        action = self._meanwhile.pop(method, None)
        if action is not None:
            await action()

    def _find(self, table: dict[str, dict[str, str]], key: str, value: str) -> CrmRecord | None:
        found = next((i for i, p in table.items() if p.get(key) == value), None)
        return None if found is None else CrmRecord(found, {})

    def _upsert(
        self, table: dict[str, dict[str, str]], key: str, value: str, properties: dict[str, str]
    ) -> CrmRecord:
        found = [i for i, p in table.items() if p.get(key) == value]
        record_id = found[0] if found else str(next(self._ids))
        table.setdefault(record_id, {key: value}).update(properties)
        self._written_by_us(record_id, properties)
        self.writes.append(("upsert", record_id, dict(properties)))
        return CrmRecord(record_id, dict(table[record_id]), new=not found)

    def _run(self, method: str, http_method: str, apply: Callable[[], T]) -> T:
        failure = next((f for f in self._failures if f[0] == method), None)
        if failure is None:
            try:
                result = apply()
            except CrmPermanentError as exc:
                record_call(CallRecord(http_method, method, exc.status, 1))
                raise
            record_call(CallRecord(http_method, method, 200, 1))
            return result
        self._failures.remove(failure)
        _, error, applied = failure
        if applied:
            apply()
        record_call(
            CallRecord(
                http_method,
                method,
                getattr(error, "status", None),
                1,
                getattr(error, "correlation_id", None),
            )
        )
        raise error
