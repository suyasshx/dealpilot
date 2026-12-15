"""Types shared between the queue and the job handlers."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.core.config import Settings


class PermanentError(Exception):
    """Retrying cannot help (bad payload, missing row). The job goes straight to dead."""


class RetryLater(Exception):
    """Not a failure: try again in `delay` seconds without using up an attempt (e.g. an API
    asked us to slow down)."""

    def __init__(self, delay: float, reason: str) -> None:
        super().__init__(reason)
        self.delay = delay


@dataclass(frozen=True)
class JobContext:
    job_id: uuid.UUID
    attempt: int
    correlation_id: str
    settings: Settings


# A handler does its database work in the session it is given. It must not commit:
# the runner commits the handler's writes and the job's "succeeded" in one transaction.
Handler = Callable[[AsyncSession, dict[str, Any], JobContext], Awaitable[None]]
