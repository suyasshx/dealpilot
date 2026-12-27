"""Follow-up emails and proposals from the terminal.

    dealpilot email list | show ID | approve ID | reject ID | export ID
    dealpilot email edit ID --subject "..." --body-file mail.txt     approve with changes
    dealpilot proposal price --employees 140 -f iso27001 --audit     just calculate
    dealpilot proposal draft DEAL [--years 2] [--audit] [--discount 5]
    dealpilot proposal list | show ID | approve ID | reject ID | export ID [--draft]

Decisions go through the real Slack endpoint (cli/slack.py), so the API must be running. The
rest reads the database. IDs can be shortened to a unique prefix.
"""

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import undefer

from dealpilot.cli.db import cli_session
from dealpilot.cli.slack import AsOpt, click, report, reviewer, send, submit
from dealpilot.core.config import get_settings
from dealpilot.core.money import euros
from dealpilot.db.models import Deal, Document
from dealpilot.documents.content import EmailContent, ProposalContent, day
from dealpilot.documents.export import to_eml
from dealpilot.documents.service import DraftError, draft_proposal
from dealpilot.pricing.calculator import PriceRequest, PricingError, Quote, calculate
from dealpilot.pricing.price_list import load_price_list
from dealpilot.slack.documents import APPROVE, BODY, EDIT_CALLBACK, REJECT, SUBJECT

Kind = Literal["follow_up_email", "proposal"]
email = typer.Typer(help="Follow-up emails: read, decide, export. DealPilot never sends them.")
proposal = typer.Typer(help="Proposals: price, draft, decide, export the PDF.")

YearsOpt = Annotated[int, typer.Option(help="Contract length.")]
AuditOpt = Annotated[bool, typer.Option("--audit", help="Include the certification audit.")]
DiscountOpt = Annotated[
    int, typer.Option(help="Extra discount in percent; above 10 needs an admin.")
]
OutOpt = Annotated[Path | None, typer.Option("--out", help="Where to write it.")]


async def _find(kind: Kind, prefix: str) -> tuple[Document, str]:
    async with cli_session() as s:
        rows = (
            await s.execute(
                select(Document, Deal.name)
                .join(Deal, Deal.id == Document.deal_id)
                .where(Document.kind == kind, cast(Document.id, String).like(f"{prefix.lower()}%"))
                .options(undefer(Document.pdf))
            )
        ).all()
    if len(rows) != 1:
        raise typer.BadParameter(f"{prefix!r} matches {len(rows)} documents; give more characters")
    return rows[0][0], rows[0][1]


def _list(kind: Kind, show_all: bool) -> None:
    async def load() -> list[tuple[Document, str]]:
        async with cli_session() as s:
            stmt = (
                select(Document, Deal.name)
                .join(Deal, Deal.id == Document.deal_id)
                .where(Document.kind == kind)
                .order_by(Document.created_at)
            )
            if not show_all:
                stmt = stmt.where(Document.status == "draft")
            return [(d, n) for d, n in await s.execute(stmt)]

    rows = asyncio.run(load())
    if not rows:
        typer.echo("nothing to decide" if not show_all else "none yet")
    for document, deal in rows:
        if kind == "proposal":
            quote = ProposalContent.model_validate(document.content).quote
            about = f"{euros(quote.total_cents)}{'  needs an admin' if quote.needs_admin else ''}"
        else:
            about = EmailContent.model_validate(document.content).subject
        typer.echo(
            f"{str(document.id)[:8]}  {document.status:10} v{document.version} "
            f"{deal[:34]:34} {about}"
        )


def _decide(kind: Kind, document_id: str, as_: str | None, payload: Any) -> None:
    settings = get_settings()
    document, _ = asyncio.run(_find(kind, document_id))
    report(send(settings, payload(str(document.id), reviewer(settings, as_))))
    # The endpoint answers Slack, not us: say what became of the document.
    after, _ = asyncio.run(_find(kind, str(document.id)))
    if after.status == document.status == "draft":
        typer.echo("still a draft: you may not decide it (a larger discount needs an admin)")
        raise typer.Exit(code=1)
    typer.echo(f"now {after.status}")


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    typer.echo(f"wrote {path} ({len(data):,} bytes)")


# --- email ------------------------------------------------------------------------------


@email.command("list")
def list_emails(all_: Annotated[bool, typer.Option("--all")] = False) -> None:
    """Emails waiting for a decision (or all of them)."""
    _list("follow_up_email", all_)


@email.command("show")
def show_email(document_id: str) -> None:
    """The whole email, and the facts it was allowed to use."""
    document, deal = asyncio.run(_find("follow_up_email", document_id))
    content = EmailContent.model_validate(document.content)
    typer.echo(f"{document.status}, for {deal}; written by {document.model or 'code'}\n")
    typer.echo(f"To:      {', '.join(f'{p.name} <{p.email}>' for p in content.to)}")
    typer.echo(f"Subject: {content.subject}\n\n{content.body}\n")
    typer.echo("Facts it could use: " + "; ".join(f"{k}: {v}" for k, v in content.facts.items()))


@email.command("approve")
def approve_email(document_id: str, as_: AsOpt = None) -> None:
    """Approve it as it is."""
    _decide("follow_up_email", document_id, as_, lambda i, user: click(APPROVE, i, user))


@email.command("reject")
def reject_email(document_id: str, as_: AsOpt = None) -> None:
    """Reject it."""
    _decide("follow_up_email", document_id, as_, lambda i, user: click(REJECT, i, user))


@email.command("edit")
def edit_email(
    document_id: str,
    subject: Annotated[str | None, typer.Option(help="New subject.")] = None,
    body_file: Annotated[Path | None, typer.Option(help="File with the new text.")] = None,
    as_: AsOpt = None,
) -> None:
    """Approve it with your changes (same as the Slack edit window)."""
    document, _ = asyncio.run(_find("follow_up_email", document_id))
    content = EmailContent.model_validate(document.content)
    inputs = {
        SUBJECT: subject or content.subject,
        BODY: body_file.read_text(encoding="utf-8") if body_file else content.body,
    }
    _decide(
        "follow_up_email", document_id, as_, lambda i, user: submit(EDIT_CALLBACK, i, inputs, user)
    )


@email.command("export")
def export_email(document_id: str, out: OutOpt = None) -> None:
    """Write an approved email as an .eml file: open it in your mail app and send it there."""
    document, _ = asyncio.run(_find("follow_up_email", document_id))
    if document.status != "approved":
        raise typer.BadParameter(f"this email is {document.status}; approve it first")
    content = EmailContent.model_validate(document.content)
    _write(out or Path(f"follow-up-{str(document.id)[:8]}.eml"), to_eml(content))


# --- proposal ---------------------------------------------------------------------------


def _print_quote(quote: Quote) -> None:
    for line in quote.lines:
        typer.echo(f"  {line.label:52} {euros(line.cents):>14}{'  a year' if line.yearly else ''}")
    typer.echo(f"  {'First year':52} {euros(quote.first_year_cents):>14}")
    typer.echo(
        f"  {f'Total, {quote.request.years} year(s), net':52} {euros(quote.total_cents):>14}"
    )
    if quote.needs_admin:
        typer.echo("  This discount needs an admin's approval.")


@proposal.command("price")
def price(
    employees: Annotated[int, typer.Option(help="Company size.")],
    framework: Annotated[list[str], typer.Option("--framework", "-f", help="Repeat for more.")],
    years: YearsOpt = 1,
    audit: AuditOpt = False,
    discount: DiscountOpt = 0,
) -> None:
    """Calculate a price without a deal or a database."""
    try:
        request = PriceRequest.model_validate(
            {
                "employees": employees,
                "frameworks": framework,
                "years": years,
                "include_audit": audit,
                "discount_percent": discount,
            }
        )
        _print_quote(calculate(request, load_price_list()))
    except (PricingError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None


@proposal.command("draft")
def draft(
    deal: Annotated[str, typer.Argument(help="Deal id prefix or part of its name.")],
    years: YearsOpt = 1,
    audit: AuditOpt = False,
    discount: DiscountOpt = 0,
    as_: AsOpt = None,
) -> None:
    """Price a deal as it is now and draft its proposal. Replaces one still open."""
    settings = get_settings()

    async def run() -> Document:
        async with cli_session() as s, s.begin():
            found: list[uuid.UUID] = list(
                (
                    await s.execute(
                        select(Deal.id).where(
                            or_(
                                cast(Deal.id, String).like(f"{deal.lower()}%"),
                                Deal.name.ilike(f"%{deal}%"),
                            )
                        )
                    )
                ).scalars()
            )
            if len(found) != 1:
                raise typer.BadParameter(f"{deal!r} matches {len(found)} deals")
            return await draft_proposal(
                s,
                found[0],
                settings=settings,
                actor_type="human_slack",
                actor_id=reviewer(settings, as_),
                today=datetime.now(UTC).date(),
                years=years,
                include_audit=audit,
                discount_percent=discount,
            )

    try:
        document = asyncio.run(run())
    except DraftError as exc:
        raise typer.BadParameter(str(exc)) from None
    content = ProposalContent.model_validate(document.content)
    typer.echo(f"{str(document.id)[:8]}  {content.reference} for {content.customer}")
    _print_quote(content.quote)


@proposal.command("list")
def list_proposals(all_: Annotated[bool, typer.Option("--all")] = False) -> None:
    """Proposals waiting for a decision (or all of them)."""
    _list("proposal", all_)


@proposal.command("show")
def show_proposal(document_id: str) -> None:
    """What it offers, and what became of it."""
    document, deal = asyncio.run(_find("proposal", document_id))
    content = ProposalContent.model_validate(document.content)
    typer.echo(f"{content.reference}, {document.status}, for {deal}")
    typer.echo(f"valid until {day(content.valid_until)}, price list {content.quote.price_list}")
    _print_quote(content.quote)
    typer.echo(f"sha256 {document.pdf_sha256}")


@proposal.command("approve")
def approve_proposal(document_id: str, as_: AsOpt = None) -> None:
    """Approve it: the PDF is final, and the deal's amount goes to HubSpot."""
    _decide("proposal", document_id, as_, lambda i, user: click(APPROVE, i, user))


@proposal.command("reject")
def reject_proposal(document_id: str, as_: AsOpt = None) -> None:
    """Reject it."""
    _decide("proposal", document_id, as_, lambda i, user: click(REJECT, i, user))


@proposal.command("export")
def export_proposal(
    document_id: str,
    out: OutOpt = None,
    draft: Annotated[bool, typer.Option("--draft", help="Look at one not yet approved.")] = False,
) -> None:
    """Write the PDF to a file."""
    document, _ = asyncio.run(_find("proposal", document_id))
    if document.status != "approved" and not draft:
        raise typer.BadParameter(f"this proposal is {document.status}; add --draft to look at it")
    assert document.pdf is not None
    reference = ProposalContent.model_validate(document.content).reference
    suffix = "" if document.status == "approved" else f"-{document.status}"
    _write(out or Path(f"proposal-{reference}{suffix}.pdf"), document.pdf)
