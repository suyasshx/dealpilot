"""What a document says, as data. Stored in documents.content; the PDF, the Slack message and
the exported email are all rendered from it."""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dealpilot.pricing.calculator import Quote

MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December",
)  # fmt: skip


WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def day(d: date) -> str:
    """How documents write a date: "30 June 2027", whatever the machine's language is."""
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Person(_Model):
    name: str
    email: str

    @field_validator("name")
    @classmethod
    def _one_line(cls, name: str) -> str:
        return " ".join(name.split())  # it goes into a mail header


class ProposalContent(_Model):
    reference: str
    customer: str
    prepared_for: Person | None
    prepared_by: Person
    needed_by: date | None  # the deal's approved deadline
    issued_on: date
    valid_until: date
    quote: Quote


class EmailContent(_Model):
    sender: Person
    to: tuple[Person, ...]
    subject: str = Field(pattern=r"^[^\r\n]+$")  # one line: it becomes a mail header
    body: str
    facts: dict[str, str]  # everything the text was allowed to use
