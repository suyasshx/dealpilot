"""The demo's web server: the app as it is, a door without a login, and a database per guest.
One worker does what the guests' decisions leave behind.

With one database for everybody, the first guest would approve everything and the next one would
find nothing to do, or what somebody else has typed. PostgreSQL copies a small database in a
fraction of a second (CREATE DATABASE ... TEMPLATE), so everybody gets a fresh one.
"""

import asyncio
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from dealpilot.api.app import create_app
from dealpilot.api.deps import get_session
from dealpilot.core.config import Settings
from dealpilot.core.db import make_sessionmaker
from dealpilot.db.models import User
from dealpilot.demo.build import GUEST, demo_settings
from dealpilot.demo.stand_ins import RememberedCrm, SavedAnswers
from dealpilot.outbox.relay import OutboxRelay
from dealpilot.web.login import COOKIE, keep_cookie, same_origin
from dealpilot.web.tokens import SESSION_LIFETIME, issue
from dealpilot.worker.handlers import build_handlers
from dealpilot.worker.runner import Worker

log = logging.getLogger(__name__)

KEY = "dealpilot_guest"  # the cookie that says which copy is whose
MAX_GUESTS = 25  # a copy takes about 10 MB on disk
# The status page counts the last days, but the sample calls came in when the image was built.
MOVED_TO_TODAY = ("jobs", "extractions", "llm_calls", "proposed_changes", "outbox")


class Copy:
    """One guest's database, and what works on it."""

    def __init__(self, url: URL, settings: Settings) -> None:
        self.url = url
        # Connects when it is needed. Most guests are long gone, but we can't know which.
        self.engine = create_async_engine(url, poolclass=NullPool)
        self.sessions = make_sessionmaker(self.engine)
        self._crm = RememberedCrm()
        handlers = build_handlers(SavedAnswers({}), crm=self._crm)
        self._worker = Worker(self.sessions, settings, handlers)
        self._relay = OutboxRelay(self.sessions, settings, self._crm)

    async def open(self) -> str:
        """Make it ready. Returns the session of the rep whom the guest plays."""
        async with self.sessions() as s, s.begin():
            for table in MOVED_TO_TODAY:
                newest = f"(SELECT max(created_at) FROM {table})"  # noqa: S608 - our own names
                await s.execute(
                    text(f"UPDATE {table} SET created_at = created_at + (now() - {newest})")  # noqa: S608
                )
            await self._crm.remember(s)
            rep = (await s.scalars(select(User).where(User.email == GUEST))).one()
            return await issue(s, rep, "session", SESSION_LIFETIME)

    async def work(self) -> None:
        """What the worker process does in a real installation, until nothing is left to do."""
        while await self._worker.run_once() or await self._relay.run_once():
            pass


class Guests:
    def __init__(self, template: URL, settings: Settings) -> None:
        self._template = template
        self._settings = settings
        self._copies: dict[str, Copy] = {}  # the one who came first stands first
        self._door = asyncio.Lock()

    def __contains__(self, copy: Copy) -> bool:
        return copy in self._copies.values()

    def copy_of(self, request: Request) -> Copy | None:
        return self._copies.get(request.cookies.get(KEY, ""))

    async def welcome(self, old_key: str) -> tuple[str, str]:
        """Let somebody in: (the key to their copy, their session). Who starts over gets a new
        copy for the old one."""
        async with self._door:  # one after the other: copying is the hardest work here
            if old_key in self._copies:
                await self._forget(old_key)
            while len(self._copies) >= MAX_GUESTS:
                await self._forget(next(iter(self._copies)))
            key = secrets.token_hex(16)
            copy = Copy(self.named(key), self._settings)
            self._copies[key] = copy  # first, so that nothing is left behind if the rest fails
            await self.make(copy.url)
            return key, await copy.open()

    def named(self, name: str) -> URL:
        return self._template.set(database=f"{self._template.database}_{name}")

    async def make(self, url: URL) -> None:
        await self._run(f'CREATE DATABASE "{url.database}" TEMPLATE "{self._template.database}"')

    async def drop(self, url: URL) -> None:
        await self._run(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')

    async def _forget(self, key: str) -> None:
        copy = self._copies.pop(key)
        await copy.engine.dispose()
        await self.drop(copy.url)

    async def forget_all(self) -> None:
        for key in list(self._copies):
            await self._forget(key)

    async def _run(self, statement: str) -> None:
        """Databases are made and dropped from another one, outside a transaction."""
        engine = create_async_engine(
            self._template.set(database="postgres"),
            isolation_level="AUTOCOMMIT",
            poolclass=NullPool,
        )
        async with engine.connect() as c:
            await c.execute(text(statement))


def create_demo_app(database_url: str | None = None) -> FastAPI:
    """database_url: the database that dealpilot.demo.build has filled. Nobody works on it."""
    template = make_url(database_url or os.environ["DATABASE_URL"])
    # Who has no copy is in the lobby: a copy where nobody is logged in.
    lobby = template.set(database=f"{template.database}_lobby")
    settings = demo_settings(lobby.render_as_string(hide_password=False))
    guests = Guests(template, settings)

    decided: asyncio.Queue[Copy] = asyncio.Queue()
    queued: set[Copy] = set()  # so that nobody stands in the queue twice

    def has_work(copy: Copy) -> None:
        if copy not in queued:
            queued.add(copy)
            decided.put_nowait(copy)

    async def worker() -> None:
        """One for all copies, one after the other: PostgreSQL has few connections here, and a
        tenth of a CPU can't do two things at once anyway."""
        while True:
            copy = await decided.get()
            queued.discard(copy)  # what is decided from now on needs another turn
            try:
                await copy.work()
            except Exception:
                if copy in guests:  # else its guest has left meanwhile
                    log.exception("work on a copy failed; trying again")
                    await asyncio.sleep(1)
                    has_work(copy)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await guests.drop(lobby)
        await guests.make(lobby)
        at_work = asyncio.create_task(worker())
        yield
        at_work.cancel()
        await asyncio.gather(at_work, return_exceptions=True)
        await guests.forget_all()
        await guests.drop(lobby)

    router = APIRouter(include_in_schema=False, lifespan=lifespan)

    @router.post("/demo", dependencies=[Depends(same_origin)])
    async def come_in(request: Request) -> Response:
        key, session = await guests.welcome(request.cookies.get(KEY, ""))
        response = RedirectResponse("/deals", status.HTTP_303_SEE_OTHER)
        keep_cookie(response, request, KEY, key)
        keep_cookie(response, request, COOKIE, session)
        return response

    app = create_app(settings)
    app.include_router(router)

    async def their_session(request: Request) -> AsyncIterator[AsyncSession]:
        copy = guests.copy_of(request)
        async with (copy.sessions if copy else app.state.sessionmaker)() as session:
            yield session

    app.dependency_overrides[get_session] = their_session

    @app.middleware("http")
    async def demo(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.scope["demo"] = True  # the pages say so (web/render.py)
        response = await call_next(request)
        copy = guests.copy_of(request)
        if copy and request.method == "POST":
            has_work(copy)
        return response

    return app
