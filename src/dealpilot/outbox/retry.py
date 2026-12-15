"""What to do after a failed delivery attempt. Pure: (error, failures so far) -> Decision.

rate limited (429, 477)          wait as long as HubSpot asked; doesn't count as a failure:
                                 it is about our request rate, not about this event
transient (5xx, 423, timeout,    exponential backoff with full jitter; counts. After
connection error, anything       max_failures failed attempts the event is dead.
unexpected)
permanent (other 4xx, a missing  dead now: sending the same request again can't help
deal, a bad payload)
"""

import random
from dataclasses import dataclass
from typing import Literal

from dealpilot.hubspot.client import CrmPermanentError, CrmRateLimited, CrmTransientError
from dealpilot.worker.backoff import backoff_seconds
from dealpilot.worker.types import PermanentError


@dataclass(frozen=True)
class Decision:
    action: Literal["wait", "retry", "dead"]
    delay: float | None  # seconds until the next attempt; None when dead
    counts: bool  # does this attempt count toward the dead-letter limit?
    reason: str


def after_failure(
    error: BaseException,
    *,
    failures: int,
    max_failures: int,
    base: float,
    cap: float,
    rng: random.Random | None = None,
) -> Decision:
    """failures: failed attempts before this one."""
    if isinstance(error, CrmRateLimited):
        return Decision("wait", error.retry_after, False, "rate limited by HubSpot")
    if isinstance(error, CrmPermanentError | PermanentError):
        return Decision("dead", None, True, "permanent error")
    failed = failures + 1
    if failed >= max_failures:
        return Decision("dead", None, True, f"gave up after {failed} failed attempts")
    delay = backoff_seconds(failed, base=base, cap=cap, rng=rng)
    if isinstance(error, CrmTransientError):
        delay = max(delay, error.min_delay)
    return Decision("retry", delay, True, f"failed attempt {failed} of {max_failures}")
