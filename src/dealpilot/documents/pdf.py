"""Render a proposal as a PDF. No text in it comes from a model: every word is either fixed
here or a value from the deal and the price calculation.

The same content always gives the same bytes (ReportLab's invariant mode leaves out the
creation time), so the stored hash identifies exactly what was approved.
"""

import io
from datetime import date
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.core.money import euros
from dealpilot.documents.content import ProposalContent
from dealpilot.pricing.calculator import Line

INK, MUTED, RULE = HexColor("#1b2430"), HexColor("#5d6875"), HexColor("#c9d0d8")
MARGIN = 22 * mm
PADDING = 6  # points: ReportLab's default inside the page frame
WIDTH = A4[0] - 2 * (MARGIN + PADDING)
TEXT = ParagraphStyle("text", fontName="Helvetica", fontSize=10, leading=14.5, textColor=INK)
SMALL = ParagraphStyle("small", parent=TEXT, fontSize=8.5, leading=12, textColor=MUTED)
TITLE = ParagraphStyle("title", parent=TEXT, fontName="Helvetica-Bold", fontSize=20, leading=25)
HEADING = ParagraphStyle(
    "heading", parent=TEXT, fontName="Helvetica-Bold", fontSize=11.5, spaceBefore=14, spaceAfter=4
)


def day(d: date) -> str:
    return f"{d.day} {d:%B %Y}"


def unprintable(text: str) -> str:
    """Letters the PDF's built-in font lacks. It covers Western European languages only."""
    return "".join(sorted({c for c in text if not c.encode("cp1252", "ignore")}))


def _rows(rows: list[tuple[str, str]], *, total: bool) -> Table:
    table = Table(
        [[Paragraph(escape(label), TEXT), value] for label, value in rows],
        colWidths=[WIDTH - 38 * mm, 38 * mm],
    )
    style: list[Any] = [
        ("FONT", (1, 0), (1, -1), "Helvetica", 10),
        ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (0, -1), 0),
        ("RIGHTPADDING", (1, 0), (1, -1), 0),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, RULE),
    ]
    if total:
        style += [
            ("FONT", (1, -1), (1, -1), "Helvetica-Bold", 10),
            ("LINEABOVE", (0, -1), (-1, -1), 0.9, INK),
        ]
    table.setStyle(TableStyle(style))
    return table


def _priced(lines: list[Line], total_label: str, total: int) -> Table:
    rows = [(line.label, euros(line.cents)) for line in lines]
    return _rows([*rows, (total_label, euros(total))], total=True)


def _footer(canvas: Canvas, doc: SimpleDocTemplate) -> None:
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(MUTED)
    note = "ComplyCo is a fictional company. This is a sample document."
    canvas.drawString(MARGIN + PADDING, 12 * mm, note)
    canvas.drawRightString(A4[0] - MARGIN - PADDING, 12 * mm, f"Page {doc.page}")


def render_proposal(content: ProposalContent) -> bytes:
    quote = content.quote
    years = quote.request.years
    contract = "1 year" if years == 1 else f"{years} years"
    asked = quote.request.frameworks
    scope = ", ".join(label for f, label in FRAMEWORK_LABELS.items() if f in asked)

    about = [
        ("Reference", content.reference),
        ("Date", day(content.issued_on)),
        ("Valid until", day(content.valid_until)),
        ("Scope", scope),
        ("Company size", f"{quote.request.employees} employees"),
        ("Contract", contract),
    ]
    if content.prepared_for is not None:
        about.insert(1, ("Prepared for", content.prepared_for.name))
    if content.needed_by is not None:
        about.append(("Needed by", day(content.needed_by)))
    details = Table(
        [[Paragraph(escape(k), SMALL), Paragraph(escape(v), TEXT)] for k, v in about],
        colWidths=[34 * mm, WIDTH - 34 * mm],
        style=TableStyle(
            [
                ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        ),
    )
    totals = [("First year", euros(quote.first_year_cents))]
    if years > 1:
        totals.append((f"Whole contract, {contract}", euros(quote.total_cents)))

    seller = content.prepared_by
    story: list[Flowable] = [
        Paragraph("ComplyCo", ParagraphStyle("brand", parent=HEADING, spaceBefore=0)),
        Spacer(1, 5 * mm),
        Paragraph(f"Proposal for {escape(content.customer)}", TITLE),
        Spacer(1, 4 * mm),
        details,
        Paragraph("Every year", HEADING),
        _priced([x for x in quote.lines if x.yearly], "Total per year", quote.yearly_cents),
        Paragraph("Once", HEADING),
        _priced([x for x in quote.lines if not x.yearly], "Total once", quote.once_cents),
        Paragraph("In total", HEADING),
        _rows(totals, total=True),
        Spacer(1, 6 * mm),
        Paragraph(
            "All prices are in euros and net; VAT is added where it applies. "
            f"They follow ComplyCo's price list {escape(quote.price_list)} and hold until "
            f"{day(content.valid_until)}.",
            SMALL,
        ),
        Spacer(1, 3 * mm),
        Paragraph(
            f"To accept, or with any question, write to {escape(seller.name)}"
            f"{f', {escape(seller.title)}' if seller.title else ''}: {escape(seller.email)}.",
            TEXT,
        ),
    ]
    out = io.BytesIO()
    SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=20 * mm,
        bottomMargin=MARGIN,
        title=f"Proposal {content.reference}",
        author="ComplyCo",
        invariant=1,
    ).build(story, onFirstPage=_footer, onLaterPages=_footer)
    return out.getvalue()
