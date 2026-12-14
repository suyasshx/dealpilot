from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dealpilot.db.models import Account, AuditLog, Contact, Deal, Interaction, Job, User
from dealpilot.worker.runner import Worker
from tests.integration.helpers import fixture_payload, post_payload

Sessions = async_sessionmaker[AsyncSession]


async def deliver(client: AsyncClient, worker: Worker, payload: dict[str, Any], key: str) -> None:
    response = await post_payload(client, payload, key=key)
    assert response.status_code == 202, response.text
    while await worker.run_once():
        pass


async def all_of(sessions: Sessions, model: Any) -> list[Any]:
    async with sessions() as s:
        return list((await s.execute(select(model))).scalars())


async def test_call_creates_account_deal_contacts_and_interaction(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    await deliver(client, worker, fixture_payload("brandt_discovery_call"), "k1")

    [account] = await all_of(sessionmaker, Account)
    [deal] = await all_of(sessionmaker, Deal)
    [interaction] = await all_of(sessionmaker, Interaction)
    contacts = await all_of(sessionmaker, Contact)
    jobs = {j.kind: j for j in await all_of(sessionmaker, Job)}

    assert account.domain == "brandt-spedition.example"
    assert account.name == "Brandt Spedition"
    assert deal.account_id == account.id
    assert deal.stage == "discovery"
    assert sorted(c.email for c in contacts) == [
        "k.vogel@brandt-spedition.example",
        "m.lenz@brandt-spedition.example",
    ]
    assert interaction.deal_id == deal.id
    assert interaction.kind == "call"
    assert "Markus Lenz: I sign it." in interaction.content
    internal = {p["email"]: p["internal"] for p in interaction.participants}
    assert internal["jonas.weber@complyco.example"] is True
    # One webhook drives the whole chain: process -> extract -> propose -> notify.
    assert set(jobs) == {
        "process_raw_event", "extract_interaction", "propose_changes", "notify_review",
    }  # fmt: skip
    assert {j.status for j in jobs.values()} == {"succeeded"}

    actions = {a.action for a in await all_of(sessionmaker, AuditLog)}
    assert {"account.created", "deal.created", "interaction.created",
            "extraction.succeeded", "change.proposed"} <= actions  # fmt: skip
    # One correlation ID follows the work from the webhook through every job and audit row.
    webhook_cid = jobs["process_raw_event"].correlation_id
    assert {j.correlation_id for j in jobs.values()} == {webhook_cid}
    assert {a.correlation_id for a in await all_of(sessionmaker, AuditLog)} == {webhook_cid}


async def test_follow_up_email_lands_on_the_same_deal(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    await deliver(client, worker, fixture_payload("brandt_discovery_call"), "k1")
    await deliver(client, worker, fixture_payload("brandt_pricing_email"), "k2")

    assert len(await all_of(sessionmaker, Account)) == 1
    assert len(await all_of(sessionmaker, Deal)) == 1
    assert len(await all_of(sessionmaker, Contact)) == 2
    interactions = await all_of(sessionmaker, Interaction)
    assert sorted(i.kind for i in interactions) == ["call", "email"]
    assert len({i.deal_id for i in interactions}) == 1


async def test_different_prospects_get_separate_accounts(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    for name in ["brandt_discovery_call", "kessler_tisax_demo_call", "lumen_soc2_discovery_call"]:
        await deliver(client, worker, fixture_payload(name), name)
    domains = sorted(a.domain for a in await all_of(sessionmaker, Account))
    assert domains == [
        "brandt-spedition.example",
        "kessler-praezision.example",
        "lumenhealth.example",
    ]
    assert len(await all_of(sessionmaker, Deal)) == 3


async def test_same_call_under_new_idempotency_key_creates_one_interaction(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("lumen_soc2_discovery_call")
    await deliver(client, worker, payload, "first-key")
    await deliver(client, worker, payload, "second-key")  # recorder re-sent it later
    assert len(await all_of(sessionmaker, Interaction)) == 1
    assert {j.status for j in await all_of(sessionmaker, Job)} == {"succeeded"}


async def test_internal_only_call_is_stored_unmatched(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    payload = fixture_payload("lumen_soc2_discovery_call")
    payload["call_id"] = "rec_internal"
    payload["participants"] = [{"name": "Jonas Weber", "email": "jonas.weber@complyco.example"}]
    await deliver(client, worker, payload, "internal")

    [interaction] = await all_of(sessionmaker, Interaction)
    assert interaction.deal_id is None
    assert interaction.account_id is None
    assert await all_of(sessionmaker, Account) == []
    [entry] = await all_of(sessionmaker, AuditLog)
    assert entry.action == "interaction.unmatched"


async def test_new_deal_is_owned_by_the_rep_on_the_call(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    async with sessionmaker() as s, s.begin():
        s.add(User(name="Jonas Weber", email="jonas.weber@complyco.example"))
    await deliver(client, worker, fixture_payload("brandt_discovery_call"), "k1")
    [user] = await all_of(sessionmaker, User)
    [deal] = await all_of(sessionmaker, Deal)
    assert deal.owner_id == user.id


async def test_closed_deal_is_not_reused(
    client: AsyncClient, worker: Worker, sessionmaker: Sessions
) -> None:
    await deliver(client, worker, fixture_payload("brandt_discovery_call"), "k1")
    async with sessionmaker() as s, s.begin():
        deal = (await s.execute(select(Deal))).scalar_one()
        deal.stage = "closed_lost"
    await deliver(client, worker, fixture_payload("brandt_pricing_email"), "k2")
    deals = await all_of(sessionmaker, Deal)
    assert sorted(d.stage for d in deals) == ["closed_lost", "discovery"]
