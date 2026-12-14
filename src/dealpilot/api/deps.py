"""FastAPI dependencies. Engine and settings live on app.state so tests can inject their own."""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.core.config import Settings
from dealpilot.slack.client import SlackClient


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_slack(request: Request) -> SlackClient | None:
    slack: SlackClient | None = request.app.state.slack
    return slack
