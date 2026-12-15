from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.core.config import get_settings
from dealpilot.core.db import make_engine, make_sessionmaker


@asynccontextmanager
async def cli_session() -> AsyncIterator[AsyncSession]:
    """A session on DATABASE_URL for one CLI command; the engine is closed afterwards."""
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            yield session
    finally:
        await engine.dispose()
