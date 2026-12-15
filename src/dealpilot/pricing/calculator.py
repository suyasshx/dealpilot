"""What a deal costs. Pure functions: the same request and price list give the same quote.

No model is involved anywhere here. Amounts are whole cents (int), never floats, and there
is one rounding rule: a discount is rounded half up to a cent, once, when it is calculated.
Everything after that only adds and subtracts, so the lines always add up to the totals.
"""

from pydantic import BaseModel, ConfigDict

from dealpilot.agents.schema import Framework
from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.pricing.price_list import PriceList, SizePrices


class PricingError(ValueError):
    """The request can't be priced. The message is meant for the rep."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PriceRequest(_Model):
    employees: int | None
    frameworks: tuple[Framework, ...]
    years: int = 1
    include_audit: bool = False
    discount_percent: int = 0  # agreed with the customer, on top of the list's own discounts


class Line(_Model):
    label: str
    cents: int  # negative for a discount
    yearly: bool  # charged every year of the contract, or once


class Quote(_Model):
    price_list: str
    request: PriceRequest
    lines: tuple[Line, ...]
    yearly_cents: int
    once_cents: int
    first_year_cents: int
    total_cents: int  # over the whole contract
    needs_admin: bool  # the extra discount is more than a rep can approve


def euros(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}€{abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def percent_of(cents: int, percent: int) -> int:
    """Rounded half up to a whole cent."""
    return (cents * percent + 50) // 100


def calculate(request: PriceRequest, prices: PriceList) -> Quote:
    size = _size(request.employees, prices)
    # In the order of FRAMEWORK_LABELS and without duplicates, however they were given.
    frameworks = [f for f in FRAMEWORK_LABELS if f in request.frameworks]
    if not frameworks:
        raise PricingError("no framework is set for this deal yet")
    discounts = prices.discounts
    if request.years not in discounts.by_years:
        offered = ", ".join(str(y) for y in sorted(discounts.by_years))
        raise PricingError(f"contracts run for {offered} years, not {request.years}")
    if not 0 <= request.discount_percent <= discounts.admin_max:
        raise PricingError(f"the extra discount must be between 0 and {discounts.admin_max}%")

    lines = [
        Line(label=f"{FRAMEWORK_LABELS[f]} subscription", cents=size.yearly[f] * 100, yearly=True)
        for f in frameworks
    ]
    yearly = sum(line.cents for line in lines)
    for reason, percent in (
        (f"{len(frameworks)} frameworks", discounts.by_framework_count.get(len(frameworks), 0)),
        (f"{request.years}-year contract", discounts.by_years[request.years]),
        ("agreed discount", request.discount_percent),
    ):
        if percent:
            off = percent_of(yearly, percent)
            lines.append(Line(label=f"{percent}% off: {reason}", cents=-off, yearly=True))
            yearly -= off

    once_lines = [Line(label="Onboarding", cents=size.onboarding * 100, yearly=False)]
    if request.include_audit:
        once_lines += [
            Line(
                label=f"{FRAMEWORK_LABELS[f]} certification audit (external auditor)",
                cents=size.audit[f] * 100,
                yearly=False,
            )
            for f in frameworks
            if f in size.audit
        ]
    once = sum(line.cents for line in once_lines)
    return Quote(
        price_list=prices.version,
        request=request,
        lines=(*lines, *once_lines),
        yearly_cents=yearly,
        once_cents=once,
        first_year_cents=yearly + once,
        total_cents=yearly * request.years + once,
        needs_admin=request.discount_percent > discounts.rep_max,
    )


def _size(employees: int | None, prices: PriceList) -> SizePrices:
    if employees is None or employees < 1:
        raise PricingError("the company's number of employees is not known")
    for size in prices.sizes:
        if employees <= size.max_employees:
            return size
    raise PricingError(
        f"{employees} employees is above the price list ({prices.sizes[-1].max_employees}); "
        "this needs an individual offer"
    )
