"""Prices come from code and a price list, so they can be checked like any other code."""

from itertools import combinations, product

import pytest
from pydantic import ValidationError

from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.core.money import euros
from dealpilot.pricing.calculator import (
    PriceRequest,
    PricingError,
    Quote,
    calculate,
    percent_of,
)
from dealpilot.pricing.price_list import CURRENT, load_price_list

PRICES = load_price_list()


def price(employees: int | None = 140, *frameworks: str, **options: object) -> Quote:
    request = {"employees": employees, "frameworks": frameworks or ("iso27001",), **options}
    return calculate(PriceRequest.model_validate(request), PRICES)


def test_a_first_contract_with_the_audit_included() -> None:
    # Brandt Spedition: 140 people, ISO 27001, and one number that covers the audit too.
    quote = price(140, "iso27001", include_audit=True)
    assert [(line.label, line.cents, line.yearly) for line in quote.lines] == [
        ("ISO 27001 subscription", 12_000_00, True),
        ("Onboarding", 6_000_00, False),
        ("ISO 27001 certification audit (external auditor)", 8_500_00, False),
    ]
    assert (quote.yearly_cents, quote.once_cents) == (12_000_00, 14_500_00)
    assert quote.first_year_cents == quote.total_cents == 26_500_00
    assert (quote.price_list, quote.needs_admin) == (CURRENT, False)


def test_discounts_apply_one_after_the_other() -> None:
    quote = price(140, "gdpr", "iso27001", years=3, discount_percent=7)
    assert [(line.label, line.cents) for line in quote.lines if line.yearly] == [
        ("ISO 27001 subscription", 12_000_00),
        ("GDPR subscription", 4_800_00),
        ("10% off: 2 frameworks", -1_680_00),  # of 16,800
        ("10% off: 3-year contract", -1_512_00),  # of 15,120
        ("7% off: agreed discount", -952_56),  # of 13,608
    ]
    assert quote.yearly_cents == 12_655_44
    assert quote.total_cents == 3 * 12_655_44 + 6_000_00


@pytest.mark.parametrize(
    ("cents", "percent", "expected"),
    [(1000, 10, 100), (1005, 10, 101), (1004, 10, 100), (50, 1, 1), (49, 1, 0), (0, 10, 0)],
)
def test_a_discount_rounds_half_up_to_a_cent(cents: int, percent: int, expected: int) -> None:
    assert percent_of(cents, percent) == expected


@pytest.mark.parametrize(
    ("employees", "yearly_euros"),
    [(1, 7_500), (100, 7_500), (101, 12_000), (250, 12_000), (251, 24_000), (1000, 24_000)],
)
def test_company_size_boundaries(employees: int, yearly_euros: int) -> None:
    assert price(employees).yearly_cents == yearly_euros * 100


@pytest.mark.parametrize(
    ("employees", "options", "message"),
    [
        (None, {}, "number of employees is not known"),
        (0, {}, "number of employees is not known"),
        (1001, {}, "needs an individual offer"),
        (140, {"frameworks": ()}, "no framework is set"),
        (140, {"years": 4}, "contracts run for 1, 2, 3 years"),
        (140, {"discount_percent": 26}, "between 0 and 25%"),
        (140, {"discount_percent": -1}, "between 0 and 25%"),
    ],
)
def test_what_cannot_be_priced(
    employees: int | None, options: dict[str, object], message: str
) -> None:
    with pytest.raises(PricingError, match=message):
        price(employees, **options)


def test_an_unknown_framework_is_rejected() -> None:
    with pytest.raises(ValidationError):
        price(140, "iso9001")


@pytest.mark.parametrize(("percent", "needs_admin"), [(0, False), (10, False), (11, True)])
def test_a_larger_discount_needs_an_admin(percent: int, needs_admin: bool) -> None:
    assert price(discount_percent=percent).needs_admin is needs_admin


def test_order_and_duplicates_do_not_change_the_price() -> None:
    a = price(140, "gdpr", "iso27001", "gdpr")
    b = price(140, "iso27001", "gdpr")
    assert (a.lines, a.total_cents) == (b.lines, b.total_cents)


def test_rules_that_hold_for_every_quote() -> None:
    names = list(FRAMEWORK_LABELS)
    sets = [c for n in range(1, len(names) + 1) for c in combinations(names, n)]
    for size, years, audit, percent in product(PRICES.sizes, (1, 2, 3), (False, True), (0, 7, 25)):
        options = {"years": years, "include_audit": audit, "discount_percent": percent}
        quotes = {c: price(size.max_employees, *c, **options) for c in sets}
        for chosen, quote in quotes.items():
            yearly = sum(line.cents for line in quote.lines if line.yearly)
            once = sum(line.cents for line in quote.lines if not line.yearly)
            assert (yearly, once) == (quote.yearly_cents, quote.once_cents)  # lines add up
            assert quote.total_cents == years * yearly + once
            for extra in set(names) - set(chosen):
                larger = quotes[tuple(n for n in names if n in {*chosen, extra})]
                assert larger.total_cents > quote.total_cents  # more is never cheaper


def test_a_quote_survives_storage_as_json() -> None:
    quote = price(140, "iso27001", "soc2", years=2, discount_percent=3)
    assert Quote.model_validate_json(quote.model_dump_json()) == quote


@pytest.mark.parametrize(
    ("cents", "text"), [(26_500_00, "€26,500.00"), (-952_56, "-€952.56"), (5, "€0.05")]
)
def test_euros(cents: int, text: str) -> None:
    assert euros(cents) == text


def test_an_unknown_price_list_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown price list"):
        load_price_list("1999-01")
