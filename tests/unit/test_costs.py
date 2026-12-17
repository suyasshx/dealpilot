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


def test_worst_case_assumes_full_output_and_that_the_prompt_is_cached() -> None:
    # 10,000 tokens x $5 (writing the cache costs 1.25x) + 16,000 x $20 per MTok
    assert worst_case_cost_usd("claude-opus-5-5", 10_000, 16_000) == Decimal("0.370000")


def test_usage_adds_up() -> None:
    total = TokenUsage(1, 2, 3, 4) + TokenUsage(10, 20, 30, 40)
    assert total == TokenUsage(11, 22, 33, 44)


def test_haiku_switches_rate_card_above_100k_prompt_tokens() -> None:
    # $0.10 / $0.50 per MTok up to 100K prompt tokens, $0.50 / $2.50 above.
    short = TokenUsage(input_tokens=100_000, output_tokens=10_000)
    long = TokenUsage(input_tokens=200_000, output_tokens=10_000)
    assert cost_usd("claude-haiku-5-5", short) == Decimal("0.015000")
    assert cost_usd("claude-haiku-5-5", long) == Decimal("0.125000")  # 0.10 + 0.025

    # The boundary: exactly 100K is the short card, one token more is the long card.
    rates = price_for("claude-haiku-5-5")
    assert rates.rates_for(100_000).input == Decimal("0.10")
    assert rates.rates_for(100_001).input == Decimal("0.50")


def test_cached_tokens_count_towards_the_prompt_length_tier() -> None:
    usage = TokenUsage(input_tokens=1_000, cache_read_input_tokens=150_000)
    # Long card: 1000 x $0.50 + 150000 x $0.05 (0.1x) per MTok
    assert cost_usd("claude-haiku-5-5", usage) == Decimal("0.008000")


def test_worst_case_for_haiku_is_cents() -> None:
    assert worst_case_cost_usd("claude-haiku-5-5", 10_000, 16_000) == Decimal("0.009250")
