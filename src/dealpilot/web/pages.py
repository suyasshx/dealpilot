"""The pages: deals, one deal, and the status. The login in front of them is login.py.

Rendered on the server, with plain links and forms and no JavaScript. A form is posted, the
decision is made by review/service.py (as for Slack and the API), and the browser is sent back
to the deal. If what somebody typed can't be taken, the page comes back with their text and the
reason.
"""

import uuid
from dataclasses import dataclass, field
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Query, Request, status
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from dealpilot.changes.fields import FIELDS
from dealpilot.core.config import Settings
from dealpilot.db.models import Deal, Document, Extraction, Interaction, ProposedChange, User
from dealpilot.documents.content import EmailContent, ProposalContent
from dealpilot.documents.export import to_eml
from dealpilot.documents.service import DraftError
from dealpilot.ops.show import backlogs, jobs_in_trouble, remarks, tables
from dealpilot.ops.status import alarms, load_status
from dealpilot.pricing.price_list import load_price_list
from dealpilot.review.service import (
    NOT_ALLOWED,
    NOT_DECIDED,
    Decision,
    email_problems,
    from_web,
    new_proposal,
    review_changes,
    review_document,
)
from dealpilot.web import login
from dealpilot.web.login import (
    MAX_BODY,
    PageUser,
    SessionDep,
    SettingsDep,
    page_user,
    same_origin,
)
from dealpilot.web.render import FOLDER, render
from dealpilot.web.transcript import cut, fold
from dealpilot.web.views import list_deals, load_deal

PER_PAGE = 50

ALREADY_DECIDED = "Somebody had already decided this, so nothing has changed."
# What the deal page says after a decision, by what was decided and the outcome. Only these: the
# address carries the two keys, never a text.
SAID = {
    "change": {
        "approved": "Approved. The new value goes to HubSpot next.",
        "edited": "Applied as you wrote it. The new value goes to HubSpot next.",
        "rejected": "Rejected. Nothing changes in the CRM.",
        "conflict": "Not applied: the deal has changed since this was proposed.",
        "already_decided": ALREADY_DECIDED,
    },
    "changes": {
        "all_approved": "Approved. The new values go to HubSpot next.",
        "some_approved": "Not all were applied: somebody had decided them already, or the deal "
        "has changed since.",
    },
    "email": {
        "approved": "Approved. Download it and send it from your mail app.",
        "edited": "Saved and approved. Download it and send it from your mail app.",
        "rejected": "Rejected. There is nothing to send.",
        "outdated": NOT_DECIDED["follow_up_email", "outdated"],
        "already_decided": ALREADY_DECIDED,
    },
    "proposal": {
        "drafted": "Drafted. Look at the PDF, then approve or reject it.",
        "approved": "Approved. Its total goes to HubSpot next, as the deal's amount.",
        "rejected": "Rejected. The deal's amount stays as it is.",
        "outdated": NOT_DECIDED["proposal", "outdated"],
        "needs_admin": NOT_DECIDED["proposal", "needs_admin"],
        "already_decided": ALREADY_DECIDED,
    },
}


@dataclass(frozen=True)
class Problem:
    """What somebody typed and we can't take: shown where they typed it."""

    at: uuid.UUID | Literal["proposal"]  # the change, the document, or the form for a new one
    messages: dict[str, str]  # input -> what is wrong with it
    typed: dict[str, str] = field(default_factory=dict)


router = APIRouter(
    include_in_schema=False,
    dependencies=[Depends(same_origin), Depends(page_user)],  # every page, also one added later
    max_body_size=MAX_BODY,
)


# --- deals --------------------------------------------------------------------------------


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/deals")


@router.get("/deals")
async def deals_page(
    request: Request,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    by = from_web(user, settings)
    found = await list_deals(session, by, limit=PER_PAGE + 1, offset=(page - 1) * PER_PAGE)
    context = {
        "user": user,
        "deals": found[:PER_PAGE],
        "page": page,
        "more": len(found) > PER_PAGE,
    }
    return render(request, "deals.html", context)


@router.get("/deals/{deal_id}")
async def deal_page(
    request: Request,
    deal_id: uuid.UUID,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    conversation: uuid.UUID | None = None,
    at: str = "",
    said: str = "",
) -> Response:
    text = SAID.get(at.partition("-")[0], {}).get(said)  # "change-<id>" is one change
    return await _deal_page(
        request, session, settings, user, deal_id, conversation, said={at: text} if text else {}
    )


async def _deal_page(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    user: User,
    deal_id: uuid.UUID,
    conversation: uuid.UUID | None = None,
    *,
    said: dict[str, str] | None = None,
    problem: Problem | None = None,
) -> Response:
    deal = await session.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such deal.")
    by = from_web(user, settings)
    detail = await load_deal(session, deal, by)
    waiting = [c for c in detail.changes if c.status == "pending"]
    # The conversation asked for, else the latest one with something to decide, else the latest.
    reading = {c.id: c.reading for c in detail.conversations}
    if conversation not in reading:
        conversation = next(iter([*(c.conversation_id for c in waiting), *reading]), None)
    source = await session.get(Interaction, conversation) if conversation else None
    changes = [c for c in detail.changes if c.conversation_id == conversation]
    turns = []
    if source is not None:
        our_people = {p["name"] for p in source.participants if p["internal"]}
        quoted = [c for c in changes if c.status != "superseded"]
        turns = cut(source.content, source.kind, quoted, our_people)
    return render(
        request,
        "deal.html",
        {
            "user": user,
            "by": by,
            "said": said or {},
            "problem": problem,
            "detail": detail,
            "deal": detail.deal,
            "source": source,
            "reading": reading.get(conversation) if conversation else None,
            "stretches": fold(turns),
            # The changes whose words are marked, numbered like footnotes.
            "number": {c.id: n for n, c in enumerate((c for t in turns for c in t.notes), 1)},
            "waiting": [c for c in changes if c.status == "pending"],
            "decided": [c for c in changes if c.status != "pending"],
            "waiting_in": [c.conversation_id for c in waiting],
            "discounts": load_price_list().discounts,
            "portal": settings.hubspot_portal_id,
        },
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if problem else status.HTTP_200_OK,
    )


def _back(
    deal_id: uuid.UUID, at: str, said: str, conversation: uuid.UUID | None = None
) -> Response:
    """To the place on the deal page where it was decided, with a message. A redirect, so that
    reloading the page doesn't send the form again. at: the id of that place."""
    query = {"at": at, "said": said}
    if conversation:
        query["conversation"] = str(conversation)
    return RedirectResponse(f"/deals/{deal_id}?{urlencode(query)}#{at}", status.HTTP_303_SEE_OTHER)


# --- decisions ----------------------------------------------------------------------------


@router.post("/changes/{change_id}/decision")
async def decide_change(
    request: Request,
    change_id: uuid.UUID,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    decision: Annotated[Decision, Form()],
    value: Annotated[str, Form()] = "",
) -> Response:
    change = await session.get(ProposedChange, change_id)
    if change is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such change.")
    extraction = await session.get(Extraction, change.extraction_id)
    assert extraction is not None
    conversation = extraction.interaction_id
    edited = None
    if decision == "edit":
        try:
            edited = FIELDS[change.field].parse_input(" ".join(value.split()))
        except ValueError as exc:
            problem = Problem(change.id, {"value": str(exc)}, {"value": value})
            return await _deal_page(
                request, session, settings, user, change.deal_id, conversation, problem=problem
            )
    results = await review_changes(
        session,
        settings,
        [change],
        by=from_web(user, settings),
        decision=decision,
        edited_value=edited,
    )
    await session.commit()  # also when it was refused: that is in the audit log
    if results is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    return _back(change.deal_id, f"change-{change.id}", results[0].outcome, conversation)


@router.post("/deals/{deal_id}/approve-all")
async def approve_all(
    deal_id: uuid.UUID,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    change: Annotated[list[uuid.UUID], Form()],
    conversation: Annotated[uuid.UUID, Form()],
) -> Response:
    """Approve the changes that were on the page. Not "all that are open": a new call may have
    come in since, and nobody has seen those."""
    seen = ProposedChange.id.in_(change), ProposedChange.deal_id == deal_id
    changes = list(await session.scalars(select(ProposedChange).where(*seen)))
    if not changes:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There are no such changes.")
    results = await review_changes(
        session, settings, changes, by=from_web(user, settings), decision="approve"
    )
    await session.commit()
    if results is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    done = all(result.outcome == "approved" for result in results)
    said = "all_approved" if done else "some_approved"
    return _back(deal_id, "changes", said, conversation)


@router.post("/documents/{document_id}/decision")
async def decide_document(
    request: Request,
    document_id: uuid.UUID,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    decision: Annotated[Decision, Form()],
    subject: Annotated[str, Form()] = "",
    body: Annotated[str, Form()] = "",
) -> Response:
    document = await session.get(Document, document_id)
    if document is None or (decision == "edit" and document.kind != "follow_up_email"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such document.")
    edited = None
    if decision == "edit":
        # Browsers send line breaks as \r\n.
        edited = (subject.strip(), body.replace("\r\n", "\n").strip())
        if problems := email_problems(*edited):
            typed = {"subject": subject, "body": body}
            problem = Problem(document.id, problems, typed)
            return await _deal_page(
                request, session, settings, user, document.deal_id, problem=problem
            )
    result = await review_document(
        session,
        settings,
        document,
        by=from_web(user, settings),
        decision=decision,
        edited=edited,
    )
    await session.commit()
    if result is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    at = "email" if document.kind == "follow_up_email" else "proposal"
    return _back(document.deal_id, at, result.outcome)


@router.post("/deals/{deal_id}/proposals")
async def draft_proposal(
    request: Request,
    deal_id: uuid.UUID,
    user: PageUser,
    session: SessionDep,
    settings: SettingsDep,
    years: Annotated[int, Form()] = 1,
    audit_included: Annotated[bool, Form(alias="audit")] = False,
    discount: Annotated[int, Form()] = 0,
) -> Response:
    """Price the deal as it is now. Replaces a proposal that is still open."""
    deal = await session.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such deal.")
    try:
        document = await new_proposal(
            session,
            settings,
            deal,
            by=from_web(user, settings),
            years=years,
            include_audit=audit_included,
            discount_percent=discount,
        )
    except DraftError as exc:  # raised before anything is written
        typed = {"years": str(years), "audit": str(audit_included), "discount": str(discount)}
        problem = Problem("proposal", {"": str(exc)}, typed)
        return await _deal_page(request, session, settings, user, deal_id, problem=problem)
    await session.commit()
    if document is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    return _back(deal_id, "proposal", "drafted")


@router.get("/documents/{document_id}/file")
async def download(document_id: uuid.UUID, session: SessionDep) -> Response:
    """A proposal as PDF, also before it is approved: somebody has to look at it first. An
    approved follow-up as a file that opens as a draft in a mail app."""
    document = await session.get(Document, document_id, options=[undefer(Document.pdf)])
    if document is not None and document.pdf is not None:
        reference = ProposalContent.model_validate(document.content).reference
        suffix = "" if document.status == "approved" else f"-{document.status}"
        return _file(
            document.pdf, "application/pdf", f'inline; filename="proposal-{reference}{suffix}.pdf"'
        )
    if document is None or document.status != "approved":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such file.")
    eml = to_eml(EmailContent.model_validate(document.content))
    name = f"follow-up-{str(document.id)[:8]}.eml"
    return _file(eml, "message/rfc822", f'attachment; filename="{name}"')


def _file(content: bytes, media_type: str, disposition: str) -> Response:
    return Response(content, media_type=media_type, headers={"Content-Disposition": disposition})


# --- status -------------------------------------------------------------------------------


@router.get("/status")
async def status_page(
    request: Request,
    user: PageUser,
    session: SessionDep,
    days: Annotated[int, Query(ge=1, le=365)] = 7,
) -> Response:
    """The numbers of `dealpilot status`."""
    current = await load_status(session, days=days)
    context = {
        "user": user,
        "days": days,
        "alarms": alarms(current),
        "backlogs": backlogs(current),
        "jobs": jobs_in_trouble(current),
        "tables": tables(current),
        "remarks": remarks(current),
    }
    return render(request, "status.html", context)


# --- errors, and how all of it is added to the app -------------------------------------------


def _is_a_person(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


async def _http_error(request: Request, exc: Exception) -> Response:
    """People get a page, programs get JSON."""
    assert isinstance(exc, StarletteHTTPException)
    if not _is_a_person(request):
        return await http_exception_handler(request, exc)
    nowhere = exc.detail == "Not Found"  # Starlette's word for an address without a route
    context = {"message": "There is nothing at this address." if nowhere else exc.detail}
    return render(request, "error.html", context, status_code=exc.status_code, headers=exc.headers)


async def _invalid(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    if not _is_a_person(request):
        return await request_validation_exception_handler(request, exc)
    context = {"message": "This address or form isn't complete."}
    return render(request, "error.html", context, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)


def add_pages(app: FastAPI) -> None:
    app.mount("/static", StaticFiles(directory=FOLDER / "static"))
    app.include_router(login.router)
    app.include_router(router)
    app.add_exception_handler(login.LoginNeeded, login.to_login_page)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid)
