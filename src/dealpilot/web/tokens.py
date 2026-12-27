"""Access tokens: what lets a person in.

A personal token is made with `dealpilot token create` and shown once. The API takes it as it
is; the login page swaps it for a session, which the browser keeps in a cookie. Both are 256
random bits. Nobody can guess that, so a plain SHA-256 is enough: slow password hashes are for
secrets people make up. The hash is all we store.
"""

import hashlib
import secrets
from datetime import timedelta
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.db.models import AccessToken, User

Kind = Literal["personal", "session"]
SESSION_LIFETIME = timedelta(hours=12)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue(session: AsyncSession, user: User, kind: Kind, lifetime: timedelta) -> str:
    """A new token for this person. This return value is the only copy of it."""
    token = f"dp_{secrets.token_urlsafe(32)}"  # the prefix lets secret scanners recognise it
    session.add(
        AccessToken(
            user_id=user.id,
            kind=kind,
            token_sha256=_hash(token),
            expires_at=func.now() + lifetime,
        )
    )
    await session.flush()
    # Clean up only now. The insert has locked the person's row, and everybody here locks that row
    # before any tokens. In the other order, a login and `token create` could wait for each other.
    await session.execute(delete(AccessToken).where(AccessToken.expires_at < func.now()))
    return token


async def person_with(session: AsyncSession, token: str, kind: Kind) -> User | None:
    """Whose token this is. None if it is unknown, expired, revoked, or of the other kind: a
    session doesn't open the API, and a personal token is no use as a cookie."""
    return await session.scalar(
        select(User)
        .join(AccessToken, AccessToken.user_id == User.id)
        .where(
            AccessToken.token_sha256 == _hash(token),
            AccessToken.kind == kind,
            AccessToken.revoked_at.is_(None),
            AccessToken.expires_at > func.now(),
        )
    )


async def log_in(session: AsyncSession, token: str) -> tuple[User, str] | None:
    """Swap a personal token for a session: whose it is, and the new session's token."""
    user = await person_with(session, token, "personal")
    if user is None:
        return None
    # revoke_all() takes the same lock. So either it sees this session, or we see its work here.
    await _lock(session, user)
    if await person_with(session, token, "personal") is None:
        return None
    return user, await issue(session, user, "session", SESSION_LIFETIME)


async def _lock(session: AsyncSession, user: User) -> None:
    await session.execute(select(User.id).where(User.id == user.id).with_for_update())


async def revoke(session: AsyncSession, token: str) -> None:
    await session.execute(
        update(AccessToken)
        .where(AccessToken.token_sha256 == _hash(token), AccessToken.revoked_at.is_(None))
        .values(revoked_at=func.now())
    )


async def revoke_all(session: AsyncSession, user: User) -> int:
    """Lock this person out everywhere, open sessions included. Returns how many tokens ended."""
    await _lock(session, user)
    ended = await session.execute(
        update(AccessToken)
        .where(
            AccessToken.user_id == user.id,
            AccessToken.revoked_at.is_(None),
            AccessToken.expires_at > func.now(),
        )
        .values(revoked_at=func.now())
        .returning(AccessToken.id)
    )
    return len(ended.all())
