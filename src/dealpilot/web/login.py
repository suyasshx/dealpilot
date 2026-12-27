"""Who is asking? The API takes a personal token in the Authorization header, the pages take the
session cookie, and neither takes the other's. So a page that somebody was lured to can't use
the API with the visitor's cookie."""

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.api.deps import get_session, get_settings
from dealpilot.core.config import Settings
from dealpilot.db.models import User
from dealpilot.web.tokens import person_with

COOKIE = "dealpilot_session"
MAX_BODY = 200_000  # bytes. The longest thing anybody sends is an edited email.

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

# auto_error=False: answer 401 ourselves, the same way for a missing and for a wrong token.
_bearer = HTTPBearer(
    auto_error=False, description="A personal token, made with `dealpilot token create EMAIL`."
)


async def api_user(
    session: SessionDep, sent: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> User:
    user = await person_with(session, sent.credentials, "personal") if sent else None
    if user is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "a valid personal token is needed",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


ApiUser = Annotated[User, Depends(api_user)]


class LoginNeeded(Exception):
    """No valid session. pages.py answers this with the login page."""


async def page_user(request: Request, session: SessionDep) -> User:
    cookie = request.cookies.get(COOKIE)
    user = await person_with(session, cookie, "session") if cookie else None
    if user is None:
        raise LoginNeeded
    return user


PageUser = Annotated[User, Depends(page_user)]


def same_origin(request: Request) -> None:
    """A browser sends our cookie with every request to us, whoever caused it. So we take a form
    only if the browser says that one of our own pages sent it."""
    if request.method in ("GET", "HEAD"):
        return
    if urlsplit(request.headers.get("origin", "")).netloc != request.headers.get("host"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "This form didn't come from DealPilot. Open the page again."
        )
