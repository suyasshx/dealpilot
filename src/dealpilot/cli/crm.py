"""CRM setup commands.

dealpilot crm seed                         load data/synthetic/crm_seed.json (idempotent)
dealpilot crm link-slack EMAIL SLACK_ID    map a rep to their Slack user (for reviews)
"""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from dealpilot.core.config import get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.db.models import Account, Deal, User

app = typer.Typer(help="Seed and configure the CRM mirror.")
DEFAULT_SEED = Path(__file__).resolve().parents[3] / "data" / "synthetic" / "crm_seed.json"


async def seed_crm(data: dict[str, Any]) -> tuple[int, int, int]:
    """Insert users, accounts and one open deal per account. Existing rows are left alone,
    so running it twice changes nothing."""
    engine = make_engine(get_settings().database_url)
    users = accounts = deals = 0
    try:
        async with make_sessionmaker(engine)() as s, s.begin():
            for u in data["users"]:
                result = await s.execute(
                    pg_insert(User)
                    .values(id=uuid.uuid4(), name=u["name"], email=u["email"].lower())
                    .on_conflict_do_nothing(index_elements=["email"])
                    .returning(User.id)
                )
                users += result.scalar_one_or_none() is not None
            for a in data["accounts"]:
                account_id = (
                    await s.execute(
                        pg_insert(Account)
                        .values(
                            id=uuid.uuid4(),
                            name=a["name"],
                            domain=a["domain"],
                            industry=a["industry"],
                            country=a["country"],
                            employee_count=a["employee_count"],
                        )
                        .on_conflict_do_nothing(index_elements=["domain"])
                        .returning(Account.id)
                    )
                ).scalar_one_or_none()
                if account_id is None:
                    continue  # account (and its deal) already there
                accounts += 1
                d = a["deal"]
                owner_id = await s.scalar(select(User.id).where(User.email == d["owner_email"]))
                s.add(
                    Deal(
                        account_id=account_id,
                        owner_id=owner_id,
                        name=d["name"],
                        stage=d["stage"],
                        frameworks=d["frameworks"],
                        amount_cents=d["amount_cents"],
                        next_step=d["next_step"],
                    )
                )
                deals += 1
    finally:
        await engine.dispose()
    return users, accounts, deals


@app.command()
def seed(file: Annotated[Path, typer.Option(exists=True, dir_okay=False)] = DEFAULT_SEED) -> None:
    """Load reps, accounts and deals from the synthetic CRM seed."""
    users, accounts, deals = asyncio.run(seed_crm(json.loads(file.read_text(encoding="utf-8"))))
    typer.echo(f"added {users} users, {accounts} accounts, {deals} deals")


async def _link(email: str, slack_user_id: str) -> bool:
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as s, s.begin():
            result = await s.execute(
                update(User)
                .where(User.email == email.lower())
                .values(slack_user_id=slack_user_id)
                .returning(User.id)
            )
            return result.scalar_one_or_none() is not None
    finally:
        await engine.dispose()


@app.command("link-slack")
def link_slack(email: str, slack_user_id: str) -> None:
    """Map a rep (by email) to their Slack user id, e.g. U0123ABCD."""
    if not asyncio.run(_link(email, slack_user_id)):
        raise typer.BadParameter(f"no user with email {email}")
    typer.echo(f"{email} -> {slack_user_id}")
