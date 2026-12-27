import uuid

import pytest

from dealpilot.db.models import Deal, ProposedChange
from dealpilot.review.service import Reviewer, email_problems, review_changes
from tests.conftest import make_settings

OWNER = uuid.uuid4()


def person(user_id: uuid.UUID | None, *, is_admin: bool = False) -> Reviewer:
    return Reviewer("human_slack", "U1", user_id, is_admin)


@pytest.mark.parametrize(
    ("by", "owner_id", "may"),
    [
        (person(OWNER), OWNER, True),
        (person(uuid.uuid4()), OWNER, False),
        (person(None), OWNER, False),
        (person(None), None, False),  # nobody we know and nobody's deal: not a match
        (person(None, is_admin=True), OWNER, True),
        (person(None, is_admin=True), None, True),
    ],
)
def test_the_owner_and_admins_may_decide(
    by: Reviewer, owner_id: uuid.UUID | None, may: bool
) -> None:
    assert by.may_decide(Deal(name="Brandt", owner_id=owner_id)) is may


async def test_one_permission_never_covers_a_second_deal() -> None:
    changes = [ProposedChange(deal_id=uuid.uuid4()) for _ in range(2)]
    with pytest.raises(ValueError, match="one deal at a time"):
        await review_changes(
            None,  # type: ignore[arg-type]  # refused before it asks the database anything
            make_settings(),
            changes,
            by=person(OWNER),
            decision="approve",
        )


def test_an_edited_email_only_has_to_be_an_email() -> None:
    assert email_problems("See you Friday", "Hi Katrin, it costs €5.") == {}
    assert set(email_problems("", "")) == {"subject", "body"}
    assert set(email_problems("Two\nlines", "Text")) == {"subject"}
    assert set(email_problems("Two\rlines", "Text")) == {"subject"}
