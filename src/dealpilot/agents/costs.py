"""LLM cost estimation from token usage, at public list prices (USD per million tokens).

An estimate for budgets and dashboards, not an invoice. An unknown model raises instead of
silently costing $0, so a model change can't switch budget enforcement off by accident.
"""

from dataclasses import dataclass
from decimal import Decimal

_M = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write: Decimal  # 5-minute cache writes: 1.25x input


def _price(inp: str, out: str, cache_read: str) -> Price:
    i = Decimal(inp)
    return Price(i, Decimal(out), Decimal(cache_read), i * Decimal("1.25"))


# Models we run, plus likely server-side refusal-fallback targets. Add a row (from the
# public pricing page) before switching models.
PRICES: dict[str, Price] = {
    "claude-opus-5-5": _price("4.00", "20.00", "0.20"),
    "claude-sonnet-5-5": _price("2.00", "10.00", "0.10"),
    "claude-opus-5": _price("5.00", "25.00", "0.50"),
    "claude-opus-4-8": _price("5.00", "25.00", "0.50"),
}
# When a response names a model missing above, bill it at the highest known rates: an
# overestimate keeps the budget safe, an underestimate wouldn't.
MOST_EXPENSIVE = max(PRICES.values(), key=lambda p: (p.output, p.input))


class UnknownModelPrice(KeyError):
    pass


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0  # includes thinking tokens
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_creation_input_tokens + other.cache_creation_input_tokens,
            self.cache_read_input_tokens + other.cache_read_input_tokens,
        )


def price_for(model: str, *, strict: bool = True) -> Price:
    """strict=True for models we choose (fail fast on a typo); False for models the API
    reports back, where a paid call must still be recorded."""
    if model in PRICES:
        return PRICES[model]
    if strict:
        raise UnknownModelPrice(f"no price configured for model {model!r}")
    return MOST_EXPENSIVE


def cost_usd(model: str, usage: TokenUsage, *, strict: bool = True) -> Decimal:
    p = price_for(model, strict=strict)
    total = (
        usage.input_tokens * p.input
        + usage.output_tokens * p.output
        + usage.cache_read_input_tokens * p.cache_read
        + usage.cache_creation_input_tokens * p.cache_write
    ) / _M
    return total.quantize(Decimal("0.000001"))


def worst_case_cost_usd(model: str, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Upper bound for one call, used to refuse a call that could break the budget."""
    return cost_usd(model, TokenUsage(input_tokens=input_tokens, output_tokens=max_output_tokens))
