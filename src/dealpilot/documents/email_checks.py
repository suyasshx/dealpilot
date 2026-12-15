"""What a drafted follow-up must not say, checked in code.

The writer gets a few approved facts and may only rephrase them. So anything that looks like
a fact and isn't one of those is a mistake: a number, a date, a deadline, a price, a
framework. This can't catch every invented sentence. It catches the kind that costs money or
trust when a rep overlooks it, and a person still approves every email.
"""

import re
from collections.abc import Mapping

from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.documents.content import MONTHS, WEEKDAYS


def _names(full: tuple[str, ...], *more: str) -> str:
    """For a pattern: every name with its short form, as in "June" and "Jun"."""
    return "|".join([*full, *(name[:3] for name in full), *more])


_NUMBER = re.compile(r"\d+(?:[.,:/-]\d+)*")
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_DATE = re.compile(
    rf"(?:\b{_DAY}\s+(?:of\s+)?)?\b({_names(MONTHS, 'Sept')})\b\.?"
    rf"(?:\s+{_DAY}\b)?(?:,?\s+(\d{{4}})\b)?",
    re.I,
)
_WEEKDAY = re.compile(rf"\b({_names(WEEKDAYS, 'Tues', 'Thurs')})s?\b", re.I)
# Allowed only where the facts use the same words.
_ONLY_IF_A_FACT: dict[str, re.Pattern[str]] = {
    "money": re.compile(
        r"[€$£%]|\b(?:eur|euros?|usd|dollars?|gbp|pounds?|chf|francs?|thousands?|millions?"
        r"|prices?|pricing|costs?|budgets?|discounts?|percent|fees?)\b|(?<!feel )\bfree\b",
        re.I,
    ),
    "a time": re.compile(
        r"\b(?:today|tonight|tomorrow|(?:this|next|coming) (?:week|month|quarter|year)"
        r"|end of (?:the )?(?:day|week|month|quarter|year)"
        r"|(?:with)?in (?:a|the|\w+) (?:few )?(?:hours?|days?|weeks?|months?))\b",
        re.I,
    ),
    "a promise": re.compile(r"\b(?:guarante|ensur|assur|promis)\w*|\bwithout delays?\b", re.I),
    "a link or an address": re.compile(r"https?:|www\.|@", re.I),
    "a placeholder": re.compile(r"[\[\]{}<>]|\b(?:TBD|XXX)\b"),
}
_GREETING = re.compile(r"^\s*(?:hi|hello|dear|good (?:morning|afternoon))\b", re.I)
_SIGN_OFF = re.compile(r"\b(?:best|kind|warm) regards\b|\bsincerely\b|\bbest wishes\b", re.I)


type _Date = tuple[str | None, str, str | None]  # day, month, year, as far as given


def _dates(text: str) -> dict[str, _Date]:
    """Every mention of a month, with the day and year next to it."""
    out: dict[str, _Date] = {}
    for m in _DATE.finditer(text):
        before, month, after, year = m.groups()
        day = before or after
        if month.lower() == "may" and not (day or year):
            continue  # "May I suggest" is not a date
        out[m.group(0).strip(" .\n")] = (day, month[:3].lower(), year)
    return out


def weekdays_in(text: str) -> set[str]:
    """The weekdays a text names, as "mon", "tue", ...: "Friday", "friday" and "Fri" are one."""
    return {name[:3].lower() for name in _WEEKDAY.findall(text)}


def _fits(said: _Date, known: _Date) -> bool:
    """Less exact is fine ("in June 2027"), different is not."""
    return all(s is None or s == k for s, k in zip(said, known, strict=True))


def problems(subject: str, body: str, facts: Mapping[str, str]) -> list[str]:
    """Why this draft can't be used, in words the model (and a log reader) can act on."""
    text = f"{subject}\n{body}"
    known = "\n".join(facts.values())
    out: list[str] = []

    words = len(body.split())
    if not 25 <= words <= 150:
        out.append(f"the body has {words} words; write 40 to 110")
    if len(subject) > 90 or len(subject.splitlines()) != 1:
        out.append("the subject must be one line of at most 8 words")
    if _GREETING.search(body) or _SIGN_OFF.search(body):
        out.append("leave out the greeting and the sign-off")

    real = _dates(known).values()
    # Numbers are compared outside of dates: "30 June" doesn't make "30 licenses" a fact.
    allowed = set(_NUMBER.findall(_DATE.sub(" ", known))) | {year for _, _, year in real}
    numbers = set(_NUMBER.findall(_DATE.sub(" ", text))) - allowed
    out += [f'the number "{n}" is not in the facts' for n in sorted(numbers)]
    out += [
        f'the date "{phrase}" is not in the facts'
        for phrase, said in _dates(text).items()
        if not any(_fits(said, date) for date in real)
    ]
    out += [
        f'the day "{name}" is not in the facts'
        for name in sorted(set(_WEEKDAY.findall(text)))
        if not weekdays_in(name) <= weekdays_in(known)
    ]
    out += [
        f'"{label}" is not in the facts'
        for label in FRAMEWORK_LABELS.values()
        if label.lower() in text.lower() and label.lower() not in known.lower()
    ]
    for what, pattern in _ONLY_IF_A_FACT.items():
        for match in sorted({m.group(0) for m in pattern.finditer(text)}):
            if match.lower() not in known.lower():
                out.append(f'"{match}" is {what} that is not in the facts: leave it out')
    return out
