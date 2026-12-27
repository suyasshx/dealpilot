"""Access tokens, and the commands that hand them out."""

import asyncio
import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from typer.testing import CliRunner

from dealpilot.cli import db as cli_db
from dealpilot.cli import tokens as command
from dealpilot.cli.main import app
from dealpilot.core.config import Settings
from dealpilot.db.models import AccessToken, AuditLog, User
from dealpilot.web.tokens import issue, log_in, person_with, revoke, revoke_all
from tests.integration.helpers import Sessions

DAY = timedelta(days=1)


@pytest.fixture
async def jonas(sessionmaker: Sessions) -> User:
    async with sessionmaker() as s, s.begin():
        user = User(name="Jonas Weber", email="jonas.weber@complyco.example")
        s.add(user)
    return user


async def test_a_token_opens_only_its_own_door(sessionmaker: Sessions, jonas: User) -> None:
    async with sessionmaker() as s, s.begin():
        personal = await issue(s, jonas, "personal", DAY)
        session = await issue(s, jonas, "session", DAY)
    assert personal != session
    async with sessionmaker() as s:
        found = await person_with(s, personal, "personal")
        assert found is not None
        assert found.id == jonas.id
        assert await person_with(s, session, "session") is not None
        assert await person_with(s, personal, "session") is None  # not a cookie
        assert await person_with(s, session, "personal") is None  # not an API token
        assert await person_with(s, personal + "x", "personal") is None
        assert await person_with(s, "", "personal") is None
        stored = set(await s.scalars(select(AccessToken.token_sha256)))
    assert stored == {hashlib.sha256(t.encode()).hexdigest() for t in (personal, session)}


async def test_an_expired_token_opens_nothing_and_is_cleaned_up(
    sessionmaker: Sessions, jonas: User
) -> None:
    async with sessionmaker() as s, s.begin():
        token = await issue(s, jonas, "personal", DAY)
        await s.execute(update(AccessToken).values(expires_at=func.now() - timedelta(seconds=1)))
    async with sessionmaker() as s, s.begin():
        assert await person_with(s, token, "personal") is None
        await issue(s, jonas, "session", DAY)
        assert await s.scalar(select(func.count()).select_from(AccessToken)) == 1


async def test_revoking(sessionmaker: Sessions, jonas: User) -> None:
    async with sessionmaker() as s, s.begin():
        first, second = [await issue(s, jonas, "session", DAY) for _ in range(2)]
        await issue(s, jonas, "personal", DAY)
        await revoke(s, first)  # what logging out does
    async with sessionmaker() as s, s.begin():
        assert await person_with(s, first, "session") is None
        assert await person_with(s, second, "session") is not None
        assert await revoke_all(s, jonas) == 2  # the other session and the personal token
        assert await person_with(s, second, "session") is None
        assert await revoke_all(s, jonas) == 0


async def test_revoking_during_a_login_ends_that_session_too(
    sessionmaker: Sessions, jonas: User
) -> None:
    async with sessionmaker() as s, s.begin():
        token = await issue(s, jonas, "personal", DAY)

    async def revoke_everything() -> int:
        async with sessionmaker() as s, s.begin():
            return await revoke_all(s, jonas)

    async with sessionmaker() as s, s.begin():
        logged_in = await log_in(s, token)
        assert logged_in is not None
        revoking = asyncio.create_task(revoke_everything())
        await asyncio.wait([revoking], timeout=0.3)
        assert not revoking.done()  # it waits until the session is there to be seen
    assert await revoking == 2
    async with sessionmaker() as s, s.begin():
        assert await person_with(s, logged_in[1], "session") is None
        assert await log_in(s, token) is None


async def test_making_a_token_during_a_login(sessionmaker: Sessions, jonas: User) -> None:
    """Both need Jonas's row, and both clean up the same expired token. Neither may fail."""
    async with sessionmaker() as s, s.begin():
        token = await issue(s, jonas, "personal", DAY)
        await issue(s, jonas, "session", DAY)
        sessions = update(AccessToken).where(AccessToken.kind == "session")
        await s.execute(sessions.values(expires_at=func.now() - timedelta(seconds=1)))

    async def log_in_now() -> object:
        async with sessionmaker() as s, s.begin():
            return await log_in(s, token)

    async def make_one() -> object:
        async with sessionmaker() as s, s.begin():
            return await issue(s, jonas, "personal", DAY)

    waiting: list[asyncio.Task[object]] = []
    async with sessionmaker() as s, s.begin():
        await s.execute(select(User).where(User.id == jonas.id).with_for_update())
        for action in (log_in_now, make_one):  # they queue for his row in this order
            waiting.append(asyncio.create_task(action()))
            await asyncio.wait(waiting, timeout=0.3)
        assert not any(task.done() for task in waiting)
    assert all(await asyncio.gather(*waiting))
    async with sessionmaker() as s:
        kinds = await s.scalars(select(AccessToken.kind))
        assert sorted(kinds) == ["personal", "personal", "session"]  # the expired one is gone


async def test_the_commands(
    sessionmaker: Sessions, jonas: User, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_db, "get_settings", lambda: settings)
    monkeypatch.setattr(command, "get_settings", lambda: settings)

    async def run(*args: str) -> tuple[int, str, str]:
        # In a thread: each command starts its own event loop.
        result = await asyncio.to_thread(CliRunner().invoke, app, ["token", *args])
        return result.exit_code, result.stdout, result.stderr

    code, token, note = await run("create", "Jonas.Weber@complyco.example", "--days", "7")
    assert code == 0
    assert "Jonas Weber" in note
    assert token.strip() not in note  # so `| clip` keeps it off the screen
    async with sessionmaker() as s:
        assert await person_with(s, token.strip(), "personal") is not None

    assert (await run("revoke", jonas.email))[1].startswith("ended 1 ")
    async with sessionmaker() as s:
        assert await person_with(s, token.strip(), "personal") is None
        trail = await s.execute(
            select(AuditLog.action, AuditLog.actor_type, AuditLog.entity_id).order_by(AuditLog.id)
        )
    assert [tuple(row) for row in trail] == [
        ("token.created", "operator", jonas.id),
        ("token.revoked", "operator", jonas.id),
    ]
    assert (await run("create", "nobody@complyco.example"))[0] == 2
