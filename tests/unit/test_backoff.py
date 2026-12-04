import random

import pytest

from dealpilot.worker.backoff import backoff_seconds


@pytest.mark.parametrize(("attempt", "ceiling"), [(1, 2), (2, 4), (3, 8), (6, 64), (20, 300)])
def test_delay_stays_within_exponential_ceiling_and_cap(attempt: int, ceiling: float) -> None:
    rng = random.Random(42)
    delays = [backoff_seconds(attempt, base=2, cap=300, rng=rng) for _ in range(500)]
    assert all(0 <= d <= ceiling for d in delays)
    # Full jitter: values spread over the range instead of clustering at the ceiling.
    assert max(delays) - min(delays) > ceiling * 0.5


def test_attempt_must_start_at_one() -> None:
    with pytest.raises(ValueError, match="starts at 1"):
        backoff_seconds(0, base=2, cap=300)
