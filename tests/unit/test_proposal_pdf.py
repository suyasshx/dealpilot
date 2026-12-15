import io
from datetime import date

import pytest
from pypdf import PdfReader

from dealpilot.documents.content import Person, ProposalContent
from dealpilot.documents.pdf import render_proposal, unprintable
from dealpilot.pricing.calculator import PriceRequest, calculate
from dealpilot.pricing.price_list import load_price_list


def proposal(customer: str = "Brandt Spedition GmbH", **request: object) -> ProposalContent:
    asked = {"employees": 140, "frameworks": ("iso27001",), **request}
    return ProposalContent(
        reference="4553B648-1",
        customer=customer,
        prepared_for=Person(name="Katrin Vogel", email="k.vogel@brandt-spedition.example"),
        prepared_by=Person(
            name="Jonas Weber", email="jonas.weber@complyco.example", title="Account Executive"
        ),
        needed_by=date(2027, 6, 30),
        issued_on=date(2026, 12, 16),
        valid_until=date(2027, 1, 15),
        quote=calculate(PriceRequest.model_validate(asked), load_price_list()),
    )


def text_of(pdf: bytes) -> str:
    pages = PdfReader(io.BytesIO(pdf)).pages
    return " ".join(" ".join(page.extract_text() for page in pages).split())


def test_the_pdf_says_what_the_quote_says() -> None:
    content = proposal(include_audit=True)
    text = text_of(render_proposal(content))
    for expected in (
        "Proposal for Brandt Spedition GmbH",
        "Reference 4553B648-1",
        "Prepared for Katrin Vogel",
        "Valid until 15 January 2027",
        "Needed by 30 June 2027",
        "ISO 27001 subscription €12,000.00",
        "Onboarding €6,000.00",
        "ISO 27001 certification audit (external auditor) €8,500.00",
        "First year €26,500.00",
        "price list 2026-12",
        "write to Jonas Weber, Account Executive: jonas.weber@complyco.example",
        "ComplyCo is a fictional company",
    ):
        assert expected in text
    assert "Whole contract" not in text  # one year: there is nothing more to add up


def test_discounts_and_the_contract_total() -> None:
    content = proposal(frameworks=("iso27001", "gdpr"), years=3, discount_percent=7)
    text = text_of(render_proposal(content))
    for expected in (
        "Scope ISO 27001, GDPR",
        "10% off: 2 frameworks -€1,680.00",
        "7% off: agreed discount -€952.56",
        "Total per year €12,655.44",
        "Whole contract, 3 years €43,966.32",
    ):
        assert expected in text


def test_the_same_content_gives_the_same_bytes() -> None:
    assert render_proposal(proposal()) == render_proposal(proposal())
    assert render_proposal(proposal()) != render_proposal(proposal(years=2))


def test_names_cannot_inject_markup() -> None:
    name = 'A & B <b>"Söhne"</b> GmbH'
    assert f"Proposal for {name}" in text_of(render_proposal(proposal(name)))


@pytest.mark.parametrize(
    ("text", "missing"), [("Bäckerei Krüger & Søn €5", ""), ("Łódź Żółw", "ŁłźŻ")]
)
def test_letters_the_font_lacks_are_found(text: str, missing: str) -> None:
    assert unprintable(text) == missing
