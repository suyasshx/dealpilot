"""Real Postgres for integration tests.

Default: a throwaway postgres:16 container via testcontainers (needs Docker; this is what CI
uses). Without Docker, point TEST_DATABASE_URL at a database whose name ends in "_test";
it is wiped and migrated at the start of the run.
"""

import asyncio
import os
import random
import shutil
from collections.abc import AsyncIterator, Iterator

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from dealpilot.api.app import create_app
from dealpilot.core.config import Settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.db.models import Account, Base, User
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.runner import Worker
from tests.conftest import REPO_ROOT, make_settings
from tests.fakes import FakeCrm, FakeLlm, FakeSlack
from tests.integration.helpers import drain, fixture_payload, post_payload


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)


def _migrate(url: str) -> None:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = url
    # Downgrade then upgrade: every test run also proves the migration round-trips.
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


async def _wipe_schema(url: str) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        name = make_url(explicit).database or ""
        if not name.endswith("_test"):
            pytest.exit(f"TEST_DATABASE_URL database {name!r} must end in _test (it gets wiped)")
        asyncio.run(_wipe_schema(explicit))
        _migrate(explicit)
        yield explicit
        return

    if shutil.which("docker") is None:
        pytest.skip("integration tests need Docker or TEST_DATABASE_URL")
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("postgres:16", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        _migrate(url)
        yield url


@pytest.fixture
def settings(database_url: str) -> Settings:
    return make_settings(database_url)


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(database_url)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        # TRUNCATE bypasses the append-only row triggers (they guard UPDATE/DELETE).
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield engine
    await engine.dispose()


@pytest.fixture
def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(engine)


@pytest.fixture
def fake_slack() -> FakeSlack:
    return FakeSlack()


@pytest.fixture
async def client(
    settings: Settings, engine: AsyncEngine, fake_slack: FakeSlack
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings, slack=fake_slack)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await app.state.engine.dispose()


@pytest.fixture
def fake_llm() -> FakeLlm:
    """Replies with valid Brandt insights by default; tests can script other replies."""
    return FakeLlm()


@pytest.fixture
def fake_crm() -> FakeCrm:
    return FakeCrm()


@pytest.fixture
def worker(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    fake_llm: FakeLlm,
    fake_slack: FakeSlack,
    fake_crm: FakeCrm,
) -> Worker:
    return Worker(
        sessionmaker,
        settings,
        build_handlers(fake_llm, fake_slack, fake_crm),
        worker_id="test-worker",
    )


@pytest.fixture
def relay(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, fake_crm: FakeCrm
) -> OutboxRelay:
    return OutboxRelay(sessionmaker, settings, fake_crm, worker_id="test", rng=random.Random(7))


@pytest.fixture
async def called(
    client: AsyncClient, worker: Worker, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """The Brandt call, processed: 3 changes applied by policy, 7 waiting for its owner, Jonas."""
    async with sessionmaker() as s, s.begin():
        s.add(
            User(name="Jonas Weber", email="jonas.weber@complyco.example", slack_user_id="UJONAS")
        )
    await post_payload(client, fixture_payload("brandt_discovery_call"), key="k1")
    await drain(worker)


@pytest.fixture
async def sized(called: None, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    """The deal can be priced: its company size is known."""
    async with sessionmaker() as s, s.begin():
        await s.execute(update(Account).values(employee_count=140))
