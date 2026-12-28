"""Who is asking? The API takes a personal token in the Authorization header, the pages take the
session cookie, and neither takes the other's. So a page that somebody was lured to can't use
the API with the visitor's cookie."""

import logging
import re
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.api.deps import get_session, get_settings
from dealpilot.core.config import Settings
from dealpilot.db import audit
from dealpilot.db.models import User
from dealpilot.web.render import render
from dealpilot.web.tokens import SESSION_LIFETIME, log_in, person_with, revoke

log = logging.getLogger(__name__)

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
    """No valid session."""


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


# --- the login page -------------------------------------------------------------------------

router = APIRouter(
    include_in_schema=False, dependencies=[Depends(same_origin)], max_body_size=MAX_BODY
)
# Where the login page may send somebody afterwards: our own pages, nothing else.
OUR_PAGES = re.compile(r"/(deals(/[0-9a-f-]{36})?|status)(\?[\w=&-]*)?")


async def to_login_page(request: Request, _: Exception) -> Response:
    """The answer to LoginNeeded: the login page, and afterwards back to where they wanted to go."""
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    back = f"?next={quote(here)}" if request.method == "GET" and OUR_PAGES.fullmatch(here) else ""
    return RedirectResponse(f"/login{back}", status.HTTP_303_SEE_OTHER)


@router.get("/login")
async def login_page(request: Request, next_: Annotated[str, Query(alias="next")] = "") -> Response:
    return render(request, "login.html", {"next": next_, "refused": False})


@router.post("/login")
async def login(
    request: Request,
    session: SessionDep,
    token: Annotated[str, Form()] = "",
    next_: Annotated[str, Form(alias="next")] = "",
) -> Response:
    """Swap a personal token for a session, which lives in the cookie for 12 hours."""
    logged_in = await log_in(session, token.strip())
    if logged_in is None:
        log.warning("login refused")
        context = {"next": next_, "refused": True}
        return render(request, "login.html", context, status_code=status.HTTP_403_FORBIDDEN)
    user, cookie = logged_in
    audit.record(
        session,
        actor_type="human_web",
        actor_id=user.email,
        action="web.login",
        entity_type="user",
        entity_id=user.id,
    )
    await session.commit()
    response = RedirectResponse(
        next_ if OUR_PAGES.fullmatch(next_) else "/deals", status.HTTP_303_SEE_OTHER
    )
    keep_cookie(response, request, COOKIE, cookie)
    return response


def keep_cookie(response: Response, request: Request, name: str, value: str) -> None:
    """For as long as a session lasts."""
    response.set_cookie(
        name,
        value,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,  # no script can read it
        samesite="lax",  # no other site can post with it
        # Only over https. On your own machine there is none, and nobody in between either.
        secure=request.url.hostname not in ("localhost", "127.0.0.1"),
    )


@router.post("/logout")
async def logout(request: Request, session: SessionDep) -> Response:
    await revoke(session, request.cookies.get(COOKIE, ""))
    await session.commit()
    response = RedirectResponse("/login", status.HTTP_303_SEE_OTHER)
    response.delete_cookie(COOKIE)
    return response
