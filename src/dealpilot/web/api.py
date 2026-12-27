"""The JSON API: read deals, decide on changes, read the status. Documented at /docs.

Everybody with a token may read. Who may decide is the same as everywhere: review/service.py.
"""

import uuid
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dealpilot.changes.fields import FIELDS
from dealpilot.db.models import Deal, ProposedChange
from dealpilot.ops.status import Status, alarms, load_status
from dealpilot.review.service import NOT_ALLOWED, from_web, review_changes
from dealpilot.web.login import MAX_BODY, ApiUser, SessionDep, SettingsDep, api_user
from dealpilot.web.views import DealDetail, DealSummary, list_deals, load_deal

Answers = dict[int | str, dict[str, Any]]
NOT_FOUND: Answers = {404: {"description": "No such deal or change"}}

router = APIRouter(
    prefix="/api",
    tags=["api"],
    dependencies=[Depends(api_user)],  # every route, also one added later
    responses={401: {"description": "No token, or one that isn't valid"}},
    max_body_size=MAX_BODY,
)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "edit", "reject"]
    value: str | None = Field(
        None,
        description="Only for `edit`: the right value, as a person would type it, such as "
        "`30000`, `2027-03-31` or `iso27001, soc2`. An empty string clears the field.",
    )

    @model_validator(mode="after")
    def _value_only_for_an_edit(self) -> Self:
        if (self.decision == "edit") != (self.value is not None):
            raise ValueError("send a value with `edit`, and only then")
        return self


class DecisionAnswer(BaseModel):
    outcome: Literal["approved", "edited", "rejected"]


class StatusAnswer(BaseModel):
    alarms: list[str]  # what needs a person now; empty: all is well
    status: Status


@router.get("/deals")
async def deals(
    user: ApiUser,
    session: SessionDep,
    settings: SettingsDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> list[DealSummary]:
    """Your own deals that wait for a decision first, then the others that do, then the rest."""
    return await list_deals(session, from_web(user, settings), limit=limit, offset=offset)


@router.get("/deals/{deal_id}", responses=NOT_FOUND)
async def deal(
    deal_id: uuid.UUID, user: ApiUser, session: SessionDep, settings: SettingsDep
) -> DealDetail:
    """One deal: its fields, every proposed change with the sentence it comes from, documents
    and history."""
    found = await session.get(Deal, deal_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such deal")
    return await load_deal(session, found, from_web(user, settings))


@router.post(
    "/changes/{change_id}/decision",
    responses={
        **NOT_FOUND,
        403: {"description": "Only the deal's owner or an admin may decide"},
        409: {"description": "Already decided, or the deal has changed since"},
    },
)
async def decide_change(
    change_id: uuid.UUID,
    body: DecisionRequest,
    user: ApiUser,
    session: SessionDep,
    settings: SettingsDep,
) -> DecisionAnswer:
    """Approve, edit or reject one proposed change. An approved value goes to HubSpot next."""
    change = await session.get(ProposedChange, change_id)
    if change is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such change")
    try:
        value = None if body.value is None else FIELDS[change.field].parse_input(body.value)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    results = await review_changes(
        session,
        settings,
        [change],
        by=from_web(user, settings),
        decision=body.decision,
        edited_value=value,
    )
    await session.commit()  # also when it was refused: that is in the audit log
    if results is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    match results[0].outcome:
        case "approved" | "edited" | "rejected" as outcome:
            return DecisionAnswer(outcome=outcome)
        case "conflict":
            why = "the deal has changed since this was proposed, so it was not applied"
        case _:
            why = "this was already decided"
    raise HTTPException(status.HTTP_409_CONFLICT, why)


@router.get("/status")
async def current_status(
    session: SessionDep, days: Annotated[int, Query(ge=1, le=365)] = 7
) -> StatusAnswer:
    """What is stuck, what the model costs and what people rejected: `dealpilot status`."""
    current = await load_status(session, days=days)
    return StatusAnswer(alarms=alarms(current), status=current)
