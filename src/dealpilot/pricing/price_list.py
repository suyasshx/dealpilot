"""The price list: data, not code. One TOML file per version in pricing/books/."""

import tomllib
from functools import lru_cache
from importlib.resources import files

from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveInt

from dealpilot.agents.schema import Framework

CURRENT = "2026-12"  # new proposals use this one; old ones keep the version they name


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SizePrices(_Model):
    """Whole euros for companies of up to max_employees."""

    max_employees: PositiveInt
    onboarding: PositiveInt
    yearly: dict[Framework, PositiveInt]
    audit: dict[Framework, PositiveInt]


class Discounts(_Model):
    """Percent off the yearly subscription."""

    by_framework_count: dict[int, NonNegativeInt]
    by_years: dict[int, NonNegativeInt]  # also the contract lengths on offer
    rep_max: NonNegativeInt
    admin_max: NonNegativeInt


class PriceList(_Model):
    version: str
    proposal_valid_days: PositiveInt
    sizes: tuple[SizePrices, ...]  # smallest first
    discounts: Discounts


@lru_cache
def load_price_list(version: str = CURRENT) -> PriceList:
    resource = files(__package__).joinpath("books", f"{version}.toml")
    if not resource.is_file():
        raise ValueError(f"unknown price list {version!r}")
    return PriceList.model_validate(tomllib.loads(resource.read_text(encoding="utf-8")))
