"""Who is asking? The API takes a personal token in the Authorization header, the pages take the
session cookie, and neither takes the other's. So a page that somebody was lured to can't use
the API with the visitor's cookie."""

from typing import Annotated

from fastapi import Depends, HTTPException, status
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
