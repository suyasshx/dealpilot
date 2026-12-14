"""`python -m dealpilot.worker`: run N concurrent job loops until SIGTERM/SIGINT."""

import asyncio
import contextlib
import logging
import signal

from dealpilot.agents.clients import build_llm_client
from dealpilot.core.config import get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.core.logging import configure_logging
from dealpilot.slack.client import build_slack_client
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.runner import Worker

log = logging.getLogger("dealpilot.worker")


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    worker = Worker(
        make_sessionmaker(engine),
        settings,
        build_handlers(build_llm_client(settings), build_slack_client(settings)),
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Graceful: loops finish the job in hand, then exit. In-flight work is never
        # abandoned mid-transaction (and if the process is killed, the lease expires).
        # NotImplementedError on Windows, where Ctrl+C raises KeyboardInterrupt instead.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    log.info(
        "worker started",
        extra={"worker_id": worker.worker_id, "concurrency": settings.worker_concurrency},
    )
    try:
        await asyncio.gather(
            *(worker.run_forever(stop) for _ in range(settings.worker_concurrency))
        )
    finally:
        await engine.dispose()
        log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
