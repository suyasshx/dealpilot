"""Who may log in to the pages and use the API.

    dealpilot token create EMAIL [--days 90]     a personal token, shown once
    dealpilot token revoke EMAIL                 end all of this person's tokens and sessions

The token goes to stdout and everything else to stderr, so `dealpilot token create EMAIL | clip`
copies it without showing it.
"""

import asyncio
import getpass
from datetime import timedelta
from typing import Annotated

import typer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.cli.db import cli_session
from dealpilot.core.config import get_settings
from dealpilot.db import audit
from dealpilot.db.models import User
from dealpilot.web.tokens import issue, revoke_all

app = typer.Typer(help="Who may log in to the pages and use the API.")


async def _find(session: AsyncSession, email: str) -> User:
    user = await session.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        raise typer.BadParameter(f"no user with email {email}")
    return user


def _record(session: AsyncSession, user: User, action: str, **context: object) -> None:
    audit.record(
        session,
        actor_type="operator",
        actor_id=getpass.getuser(),
        action=action,
        entity_type="user",
        entity_id=user.id,
        context=context,
    )


@app.command()
def create(
    email: str,
    days: Annotated[int, typer.Option(min=1, max=365, help="How long it works.")] = 90,
) -> None:
    """Make a personal token for a user (see `dealpilot crm seed`). It is shown only once."""

    async def run() -> tuple[str, str]:
        async with cli_session() as s, s.begin():
            user = await _find(s, email)
            token = await issue(s, user, "personal", timedelta(days=days))
            _record(s, user, "token.created", days=days)
            return token, user.name

    token, name = asyncio.run(run())
    typer.echo(token)
    typer.echo(
        f"\nFor {name}, for {days} days. It isn't shown again: treat it like a password.\n"
        f"Log in with it at {get_settings().api_base_url}/login, or send it to the API as\n"
        '"Authorization: Bearer <token>".',
        err=True,
    )


@app.command()
def revoke(email: str) -> None:
    """End all of a person's tokens and sessions, at once."""

    async def run() -> int:
        async with cli_session() as s, s.begin():
            user = await _find(s, email)
            ended = await revoke_all(s, user)
            _record(s, user, "token.revoked", ended=ended)
            return ended

    typer.echo(f"ended {asyncio.run(run())} token(s) and session(s) of {email}")
