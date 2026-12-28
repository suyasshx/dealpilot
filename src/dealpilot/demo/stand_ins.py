"""What the demo has instead of a language model and HubSpot. Neither costs anything, and nothing
leaves the machine."""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.agents.costs import TokenUsage
from dealpilot.agents.llm import LlmPermanentError, LlmRequest, LlmResponse
from dealpilot.db.models import Deal
from dealpilot.evals.answers import SavedAnswer
from dealpilot.hubspot.client import CrmRecord, PropertyValue
from dealpilot.hubspot.mapping import deal_properties


class SavedAnswers:
    """An LlmClient that knows the sample calls. Its answers are real: a small local model gave
    them when the evals asked it (data/evals). Asked anything else, it declines, and DealPilot
    does what it always does without a model: code writes the follow-up email."""

    max_input_tokens: int | None = None

    def __init__(self, about: Mapping[str, SavedAnswer]) -> None:
        self._about = about  # what was said in a call -> the answer about it

    async def count_input_tokens(self, request: LlmRequest) -> int:
        return 0

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        return Decimal(0)

    async def complete(self, request: LlmRequest) -> LlmResponse:
        for said, answer in self._about.items():
            if said in request.user:
                last = answer.attempts[-1]
                return LlmResponse(
                    text=last.text,
                    model=answer.model,
                    request_id=None,
                    stop_reason=last.stop_reason,
                    usage=TokenUsage(last.input_tokens, last.output_tokens),
                    cost_usd=last.cost_usd,
                    latency_ms=last.latency_ms,
                )
        raise LlmPermanentError("the demo has no model to ask")


class RememberedCrm:
    """A CrmClient that writes to memory. Nobody else edits it, so there are no conflicts."""

    def __init__(self) -> None:
        self._deals: dict[str, dict[str, str]] = {}

    async def remember(self, session: AsyncSession) -> None:
        """Hold what HubSpot would hold for a database in which everything is delivered."""
        for deal in await session.scalars(select(Deal)):
            if deal.hubspot_deal_id is not None:
                self._deals[deal.hubspot_deal_id] = deal_properties(deal)

    def paused_for(self) -> float:
        return 0.0

    async def get_deal(self, deal_id: str, properties: Sequence[str]) -> CrmRecord | None:
        held = self._deals.get(deal_id)
        return None if held is None else CrmRecord(deal_id, {p: held.get(p) for p in properties})

    async def get_deal_property(self, deal_id: str, name: str) -> PropertyValue | None:
        held = self._deals.get(deal_id)
        return None if held is None else PropertyValue(held.get(name), None, None)

    async def update_deal(self, deal_id: str, properties: dict[str, str]) -> CrmRecord:
        self._deals[deal_id].update(properties)
        return CrmRecord(deal_id)

    async def find_deal(self, dealpilot_id: str) -> CrmRecord | None:
        return None

    async def find_company(self, dealpilot_id: str) -> CrmRecord | None:
        return None

    async def upsert_deal(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        deal_id = str(1001 + len(self._deals))
        self._deals[deal_id] = dict(properties)
        return CrmRecord(deal_id, new=True)

    async def upsert_company(self, dealpilot_id: str, properties: dict[str, str]) -> CrmRecord:
        return CrmRecord(f"company of {dealpilot_id}", new=True)

    async def associate_deal_with_company(self, deal_id: str, company_id: str) -> None:
        pass
