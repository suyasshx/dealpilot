"""What a drafted follow-up must not say, checked in code.

The writer gets a few approved facts and may only rephrase them. So anything that looks like
a fact and isn't one of those is a mistake: a number, a date, a deadline, a price, a
framework. This can't catch every invented sentence. It catches the kind that costs money or
trust when a rep overlooks it, and a person still approves every email.
"""

import re
from collections.abc import Mapping

from dealpilot.changes.fields import FRAMEWORK_LABELS
from dealpilot.documents.content import MONTHS

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_NUMBER = re.compile(r"\d+(?:[.,:/-]\d+)*")
# Allowed only where the facts use the same words.
_ONLY_IF_A_FACT: dict[str, re.Pattern[str]] = {
    "money": re.compile(
        r"[€$£%]|\b(?:eur|euros?|prices?|pricing|costs?|budgets?|discounts?|percent|fees?|free)\b",
        re.I,
    ),
    "a time": re.compile(
        r"\b(?:today|tonight|tomorrow|(?:this|next|coming) (?:week|month|quarter|year)"
        r"|end of (?:the )?(?:day|week|month|quarter|year)"
        r"|(?:with)?in (?:a|the|\w+) (?:few )?(?:hours?|days?|weeks?|months?))\b",
        re.I,
    ),
    "a guarantee": re.compile(r"\bguarante\w*", re.I),
    "a link or an address": re.compile(r"https?:|www\.|@", re.I),
    "a placeholder": re.compile(r"[\[\]{}<>]|\b(?:TBD|XXX)\b"),
}
_GREETING = re.compile(r"^\s*(?:hi|hello|dear|good (?:morning|afternoon))\b", re.I)
_SIGN_OFF = re.compile(r"\b(?:best|kind|warm) regards\b|\bsincerely\b|\bbest wishes\b", re.I)


def _months(text: str) -> set[str]:
    # "May" counts only next to a number: "May I suggest" is not a date.
    found = {m for m in MONTHS if m != "May" and re.search(rf"\b{m}\b", text)}
    return found | ({"May"} if re.search(r"\d\s+May\b|\bMay\s+\d", text) else set())


def problems(subject: str, body: str, facts: Mapping[str, str]) -> list[str]:
    """Why this draft can't be used, in words the model (and a log reader) can act on."""
    text = f"{subject}\n{body}"
    known = "\n".join(facts.values())
    out: list[str] = []

    words = len(body.split())
    if not 25 <= words <= 150:
        out.append(f"the body has {words} words; write 40 to 110")
    if len(subject) > 90 or "\n" in subject or not subject.strip():
        out.append("the subject must be one line of at most 8 words")
    if _GREETING.search(body) or _SIGN_OFF.search(body):
        out.append("leave out the greeting and the sign-off")

    numbers = set(_NUMBER.findall(text)) - set(_NUMBER.findall(known))
    out += [f'the number "{n}" is not in the facts' for n in sorted(numbers)]
    out += [f'the month "{m}" is not in the facts' for m in sorted(_months(text) - _months(known))]
    out += [
        f'the day "{w}" is not in the facts'
        for w in WEEKDAYS
        if re.search(rf"\b{w}\b", text) and not re.search(rf"\b{w}\b", known)
    ]
    out += [
        f'"{label}" is not in the facts'
        for label in FRAMEWORK_LABELS.values()
        if label.lower() in text.lower() and label.lower() not in known.lower()
    ]
    for what, pattern in _ONLY_IF_A_FACT.items():
        for match in sorted({m.group(0) for m in pattern.finditer(text)}):
            if match.lower() not in known.lower():
                out.append(f'"{match}" is {what}, and it is not in the facts')
    return out
