import random

import pytest

from dealpilot.hubspot.client import CrmPermanentError, CrmRateLimited, CrmTransientError
from dealpilot.outbox.retry import Decision, after_failure
from dealpilot.worker.types import PermanentError


def decide(error: BaseException, failures: int = 0, max_failures: int = 12) -> Decision:
    return after_failure(
        error, failures=failures, max_failures=max_failures, base=2, cap=600, rng=random.Random(1)
    )


def test_a_429_waits_as_asked_and_is_not_a_failure() -> None:
    d = decide(CrmRateLimited("429", retry_after=42), failures=11)
    assert (d.action, d.delay, d.counts) == ("wait", 42, False)  # even on the last failure


@pytest.mark.parametrize(
    "error",
    [
        CrmPermanentError("400 VALIDATION_ERROR", status=400),
        CrmPermanentError("401", status=401),  # revoked token: dead, replay after fixing it
        PermanentError("deal not found"),
    ],
)
def test_permanent_errors_are_dead_at_once(error: Exception) -> None:
    d = decide(error)
    assert (d.action, d.delay) == ("dead", None)


@pytest.mark.parametrize(
    "error", [CrmTransientError("503"), TimeoutError("db"), KeyError("unexpected")]
)
def test_other_failures_back_off_with_jitter(error: Exception) -> None:
    for failures in range(10):
        d = decide(error, failures=failures)
        assert d.action == "retry"
        assert d.counts
        assert d.delay is not None
        assert 0 <= d.delay <= min(600, 2 * 2**failures)  # full jitter below the ceiling


def test_dead_after_the_failure_limit() -> None:
    assert decide(CrmTransientError("503"), failures=10).action == "retry"
    d = decide(CrmTransientError("503"), failures=11)
    assert (d.action, d.reason) == ("dead", "gave up after 12 failed attempts")


def test_locked_waits_at_least_what_hubspot_asks() -> None:
    d = decide(CrmTransientError("423", min_delay=2.0), failures=0)
    assert d.delay is not None
    assert d.delay >= 2.0
