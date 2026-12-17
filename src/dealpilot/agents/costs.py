"""LLM cost estimation from token usage, at public list prices (USD per million tokens).

An estimate for budgets and dashboards, not an invoice. An unknown model raises instead of
silently costing $0, so a model change can't switch budget enforcement off by accident.
"""

from dataclasses import dataclass
from decimal import Decimal

_M = Decimal(1_000_000)


@dataclass(frozen=True)
class Rates:
    input: Decimal
    output: Decimal
    cache_read: Decimal  # 0.1x input
    cache_write: Decimal  # 5-minute cache writes: 1.25x input


def _rates(inp: str, out: str) -> Rates:
    i = Decimal(inp)
    return Rates(i, Decimal(out), i * Decimal("0.1"), i * Decimal("1.25"))


@dataclass(frozen=True)
class Price:
    base: Rates
    # Some models switch to a second rate card when the prompt is long. The prompt length
    # (input + cache reads + cache writes) picks the card for the whole request.
    long_prompt_over: int | None = None
    long: Rates | None = None

    def rates_for(self, prompt_tokens: int) -> Rates:
        if (
            self.long
            and self.long_prompt_over is not None
            and prompt_tokens > self.long_prompt_over
        ):
            return self.long
        return self.base


# Models we run, plus likely server-side refusal-fallback targets. Add a row (from the
# public pricing page) before switching models.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(
        _rates("0.10", "0.50"), long_prompt_over=100_000, long=_rates("0.50", "2.50")
    ),
    # These two have cache-read prices below the usual 0.1x input.
    "claude-sonnet-5-5": Price(Rates(Decimal("2.00"), Decimal("10.00"), Decimal("0.10"),
                                     Decimal("2.50"))),
    "claude-opus-5-5": Price(Rates(Decimal("4.00"), Decimal("20.00"), Decimal("0.20"),
                                   Decimal("5.00"))),
    "claude-opus-5": Price(_rates("5.00", "25.00")),
    "claude-opus-4-8": Price(_rates("5.00", "25.00")),
}  # fmt: skip
# When a response names a model missing above, bill it at the highest known rates: an
# overestimate keeps the budget safe, an underestimate wouldn't.
MOST_EXPENSIVE = max(PRICES.values(), key=lambda p: (p.base.output, p.base.input))


class UnknownModelPrice(KeyError):
    pass


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0  # includes thinking tokens
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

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
    """Cost of ONE request's usage (the rate card depends on that request's prompt length)."""
    r = price_for(model, strict=strict).rates_for(usage.prompt_tokens)
    total = (
        usage.input_tokens * r.input
        + usage.output_tokens * r.output
        + usage.cache_read_input_tokens * r.cache_read
        + usage.cache_creation_input_tokens * r.cache_write
    ) / _M
    return total.quantize(Decimal("0.000001"))


def worst_case_cost_usd(model: str, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Upper bound for one call, used to refuse a call that could break the budget. The whole
    prompt is priced as a cache write, the most expensive way to send it."""
    usage = TokenUsage(cache_creation_input_tokens=input_tokens, output_tokens=max_output_tokens)
    return cost_usd(model, usage)
