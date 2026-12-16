"""`dealpilot status`: when it raises an alarm, and what it prints. The queries behind it are
tested against a real database in tests/integration/test_status.py."""

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from dealpilot.cli import status as command
from dealpilot.cli.main import app
from dealpilot.ops.status import (
    Backlog,
    ExtractionQuality,
    JobInTrouble,
    ModelUse,
    Status,
    alarms,
)

HOUR = timedelta(hours=1)


def test_no_alarm_while_work_is_moving() -> None:
    assert alarms(Status(days=7)) == []
    busy = Status(days=7, jobs=Backlog(5, 0, timedelta(minutes=2)), proposals=Backlog(9, 9, HOUR))
    assert alarms(busy) == []  # a proposal may wait for its person as long as it takes


def test_every_kind_of_stuck_work_raises_an_alarm() -> None:
    assert "2 dead job(s)" in alarms(Status(days=7, dead_jobs=2))[0]
    assert "is the worker running?" in alarms(Status(days=7, jobs=Backlog(3, 1, HOUR)))[0]
    [alarm] = alarms(Status(days=7, outbox=Backlog(3, 2, HOUR)))
    assert "2 change(s) for HubSpot open for more than 15 minutes" in alarm


def test_events_behind_a_dead_one_are_not_blamed_on_the_worker() -> None:
    s = Status(days=7, outbox=Backlog(open=3, stuck=3, oldest=HOUR), dead_events=1, held_back=3)
    [alarm] = alarms(s)
    assert "1 change(s) for HubSpot are dead and hold back 3 more" in alarm


def test_the_screen_shows_cost_dropped_facts_and_rejections() -> None:
    text = command.render(
        Status(
            days=7,
            jobs_in_trouble=[
                JobInTrouble("3f2a9c1e-x", "extract_interaction", "dead", 25 * HOUR, "boom\ntrace")
            ],
            dead_jobs=1,
            models=[ModelUse("extract", "qwen3:4b", 12, Decimal("0.5"), 470_000, 5_100, 1)],
            extractions={"qwen3:4b v2": ExtractionQuality(12, 1, 90, Counter(too_short=10))},
            decisions={
                "stage": Counter(approve=3, reject=1),
                "next_step": Counter(unasked=5, superseded=2),
            },
        )
    )
    assert "  3f2a9c1e extract_interaction   dead      1d 1h  boom\n" in text
    assert "extract      qwen3:4b     12  $0.5000  7m 50s  5.1s        1" in text
    assert "qwen3:4b v2    12       1          90  10 (10%)  10 too_short" in text
    assert "People rejected 1 (25%) of the 4 proposals they decided." in text


@pytest.mark.parametrize(("dead_jobs", "exit_code"), [(0, 0), (1, 1)])
def test_the_exit_code_tells_a_scheduled_task_to_raise_an_alarm(
    dead_jobs: int, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def no_session() -> AsyncIterator[None]:
        yield None

    async def load(_: object, *, days: int) -> Status:
        return Status(days=days, dead_jobs=dead_jobs)

    monkeypatch.setattr(command, "cli_session", no_session)
    monkeypatch.setattr(command, "load_status", load)
    result = CliRunner().invoke(app, ["status", "--days", "3"])
    assert result.exit_code == exit_code
    assert "LAST 3 DAYS" in result.stdout


def test_an_unreachable_database_is_a_message_and_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def refused() -> AsyncIterator[None]:
        raise ConnectionRefusedError("connection refused")
        yield None

    monkeypatch.setattr(command, "cli_session", refused)
    result = CliRunner().invoke(app, ["status"])
    assert result.exit_code == 2
    assert "can't read the database: connection refused" in result.stderr
