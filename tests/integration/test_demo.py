"""The demo: guests without an account, and a database for each of them."""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from dealpilot.demo import app as demo_app
from dealpilot.demo.app import KEY, MOVED_TO_TODAY, create_demo_app
from dealpilot.demo.build import build, demo_settings
from tests.integration.conftest import _migrate


async def _run(url: URL, *statements: str) -> list[str]:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as c:
        for statement in statements:
            result = await c.execute(text(statement))
    await engine.dispose()
    return [str(row[0]) for row in result] if result.returns_rows else []


@pytest.fixture(scope="module")
def sample(database_url: str) -> Iterator[URL]:
    """The sample data, as in an image that was built 40 days ago."""
    server = make_url(database_url).set(database="postgres")
    url = make_url(database_url).set(database="demo_test")
    drop = 'DROP DATABASE IF EXISTS "demo_test" WITH (FORCE)'
    asyncio.run(_run(server, drop, 'CREATE DATABASE "demo_test"'))
    address = url.render_as_string(hide_password=False)
    _migrate(address)
    asyncio.run(build(demo_settings(address)))
    older = "UPDATE {} SET created_at = created_at - interval '40 days'"
    asyncio.run(_run(url, *(older.format(table) for table in MOVED_TO_TODAY)))
    yield url
    asyncio.run(_run(server, drop))


@pytest.fixture
async def demo(sample: URL) -> AsyncIterator[FastAPI]:
    app = create_demo_app(sample.render_as_string(hide_password=False))
    async with app.router.lifespan_context(app):
        yield app


@asynccontextmanager
async def visitor(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Accept": "text/html", "Origin": "http://localhost"},
        follow_redirects=True,
    ) as client:
        yield client


async def open_deal(guest: AsyncClient, name: str) -> tuple[str, str]:
    found = re.search(rf'href="(/deals/[^"]+)">{name}', (await guest.get("/deals")).text)
    assert found is not None
    return found.group(1), (await guest.get(found.group(1))).text


async def test_a_guest_comes_in_without_an_account(demo: FastAPI) -> None:
    async with visitor(demo) as guest:
        door = await guest.get("/deals")
        assert door.url.path == "/login"
        assert "Start the demo" in door.text
        assert 'name="token"' not in door.text
        elsewhere = await guest.post("/demo", headers={"Origin": "https://evil.example"})
        assert elsewhere.status_code == 403

        inside = await guest.post("/demo")
        assert inside.url.path == "/deals"
        assert "Waiting for you" in inside.text
        assert "A demo:" in inside.text
        assert all("HttpOnly" in c for c in inside.history[0].headers.get_list("set-cookie"))
        # The calls came in when the image was built, but the last days are not empty.
        status = (await guest.get("/status")).text
        assert "Nothing is stuck." in status
        assert "<td>Budget (max)</td>" in status


async def test_every_guest_has_a_copy_and_decisions_are_carried_out(demo: FastAPI) -> None:
    async with visitor(demo) as ann, visitor(demo) as ben:
        await ann.post("/demo")
        await ben.post("/demo")
        address, page = await open_deal(ann, "Quanta")
        assert "4 changes wait for you" in page
        form = page.split("/approve-all")[1].split("</form>")[0]
        data = {name: re.findall(rf'name="{name}" value="(.*?)"', form) for name in (
            "conversation", "change")}  # fmt: skip
        assert "Approved." in (await ann.post(f"{address}/approve-all", data=data)).text

        for _ in range(100):  # after the answer, like a worker
            page = (await ann.get(address)).text
            if "written without a model" in page and "on its way to HubSpot" not in page:
                break
            await asyncio.sleep(0.05)
        assert "Nothing to decide" in page
        assert "Approved by Jonas Weber" in page
        assert "on its way to HubSpot" not in page  # delivered, to the stand-in
        assert "written without a model" in page  # the follow-up email
        assert "4 changes wait for you" in (await ben.get(address)).text


async def test_a_decision_is_not_forgotten_when_the_work_fails(
    demo: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, failures = demo_app.Copy.work, iter([True])

    async def fails_once(copy: demo_app.Copy) -> None:
        if next(failures, False):
            raise OSError("too many connections")
        await work(copy)

    monkeypatch.setattr(demo_app.Copy, "work", fails_once)
    async with visitor(demo) as guest:
        await guest.post("/demo")
        address, page = await open_deal(guest, "Quanta")
        found = re.search(r'action="(/changes/[^"]+)"', page)
        assert found is not None
        decided = await guest.post(found.group(1), data={"decision": "approve"})
        assert "on its way to HubSpot" in decided.text
        for _ in range(100):
            page = (await guest.get(address)).text
            if "on its way to HubSpot" not in page:
                break
            await asyncio.sleep(0.05)
        assert "on its way to HubSpot" not in page


async def test_quick_decisions_wait_for_one_turn_together(
    demo: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns: list[demo_app.Copy] = []
    go_on = asyncio.Event()

    async def slow(copy: demo_app.Copy) -> None:
        turns.append(copy)
        await go_on.wait()

    monkeypatch.setattr(demo_app.Copy, "work", slow)
    async with visitor(demo) as guest:
        await guest.post("/demo")
        _, page = await open_deal(guest, "Quanta")
        changes = dict.fromkeys(re.findall(r'action="(/changes/[^"]+)"', page))
        assert len(changes) == 4
        for change in changes:
            await guest.post(change, data={"decision": "approve"})
    go_on.set()
    await asyncio.sleep(0.1)
    assert len(turns) == 2  # the first decision, and all that came while it was at work


async def test_who_starts_over_gets_a_fresh_copy_for_the_old_one(
    demo: FastAPI, sample: URL
) -> None:
    async with visitor(demo) as guest:
        await guest.post("/demo")
        old = guest.cookies[KEY]
        assert (await guest.post("/demo")).url.path == "/deals"
        there = await _run(sample, "SELECT datname FROM pg_database")
        assert f"{sample.database}_{guest.cookies[KEY]}" in there
        assert f"{sample.database}_{old}" not in there


async def test_when_it_is_full_the_first_guest_leaves(
    demo: FastAPI, sample: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_app, "MAX_GUESTS", 1)
    async with visitor(demo) as ann, visitor(demo) as ben:
        await ann.post("/demo")
        await ben.post("/demo")
        assert (await ben.get("/deals")).url.path == "/deals"
        assert (await ann.get("/deals")).url.path == "/login"
        there = await _run(sample, "SELECT datname FROM pg_database")
        assert f"{sample.database}_{ben.cookies[KEY]}" in there
        assert f"{sample.database}_{ann.cookies[KEY]}" not in there


async def test_without_a_copy_there_is_nothing_to_see(demo: FastAPI) -> None:
    async with visitor(demo) as guest:
        assert (await guest.get("/health")).json()["status"] == "ok"
        guest.cookies.set(KEY, "lobby")  # not a key, only a name one could guess
        assert (await guest.get("/deals")).url.path == "/login"
        api = await guest.get("/api/deals", headers={"Authorization": "Bearer x"})
        assert api.status_code == 401
        assert (await guest.post("/webhooks/calls", content=b"{}")).status_code == 401
