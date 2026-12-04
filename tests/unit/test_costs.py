from decimal import Decimal

import pytest

from dealpilot.agents.costs import (
    MOST_EXPENSIVE,
    TokenUsage,
    UnknownModelPrice,
    cost_usd,
    price_for,
    worst_case_cost_usd,
)


def test_cost_uses_per_million_prices() -> None:
    # Opus 5.5: $4 in / $20 out per million tokens.
    usage = TokenUsage(input_tokens=1_000_000, output_tokens=100_000)
    assert cost_usd("claude-opus-5-5", usage) == Decimal("6.000000")


def test_cache_reads_and_writes_are_priced_separately() -> None:
    usage = TokenUsage(cache_read_input_tokens=1_000_000, cache_creation_input_tokens=1_000_000)
    # read $0.20 + write 1.25 x $4 = $5.20
    assert cost_usd("claude-opus-5-5", usage) == Decimal("5.200000")


def test_unknown_model_raises_when_strict() -> None:
    with pytest.raises(UnknownModelPrice):
        cost_usd("claude-typo-1", TokenUsage(input_tokens=1))


def test_unknown_model_reported_by_api_is_priced_high_not_free() -> None:
    assert price_for("claude-something-new", strict=False) == MOST_EXPENSIVE
    assert cost_usd("claude-something-new", TokenUsage(output_tokens=1000), strict=False) > 0


def test_worst_case_assumes_full_output() -> None:
    assert worst_case_cost_usd("claude-opus-5-5", 10_000, 16_000) == Decimal("0.360000")


def test_usage_adds_up() -> None:
    total = TokenUsage(1, 2, 3, 4) + TokenUsage(10, 20, 30, 40)
    assert total == TokenUsage(11, 22, 33, 44)
