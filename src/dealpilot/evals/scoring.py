"""Compare a model's answer with the labels of a call. Pure functions: no model, no files.

When does an answer contain a labelled fact? That depends on the kind of fact:
- one right answer (framework, budget, date, stage): the same value.
- people and competitors: the same name, give or take a title or a missing first name. If a
  competitor is labelled as "Unnamed ...", its quote comes from the same speaker turn.
- economic buyer and champion: the same person.
- free text (pains, objections, next steps, MEDDPICC): its quote comes from the same speaker
  turn as the label's quote. Wording can't be compared in code, but a place in the call can.
No model judges anything, so scoring is free and gives the same result every time.
"""

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from dealpilot.agents.evidence import normalize, verify_evidence
from dealpilot.agents.schema import Cited, DealInsights
from dealpilot.changes.diff import diff
from dealpilot.changes.policy import assess
from dealpilot.evals.answers import LabelledCall

WHO = {"economic_buyer": "economic buyer", "champion": "champion"}  # MEDDPICC fields for a person
ONE_RIGHT_ANSWER = (
    "framework",
    "budget",
    "deadline",
    "next step date",
    "competitor",
    "person",
    *WHO.values(),
)
FREE_TEXT = ("pain point", "objection", "next step", "compelling event", "MEDDPICC")
# Counted apart: our prompt's stage definitions overlap, so more than one stage can be right.
STAGE = "stage"

# The CRM fields that can fill themselves (changes/policy.py) and have one right answer, with
# the kind of fact each one comes from.
FILLS_ITSELF = {
    "frameworks": "framework",
    "competitors": "competitor",
    "compelling_event_date": "deadline",
    "next_step_date": "next step date",
}

NEARLY_ALL = 0.75  # this share of a quote's words in one turn: a tidied-up quote, not invented
_NOT_A_NAME = {"mr", "mrs", "ms", "dr", "herr", "frau", "signor", "signora", "and"}


@dataclass(frozen=True)
class Fact:
    kind: str
    value: str
    quote: str
    confidence: float
    slot: str = ""  # which MEDDPICC field; they are only compared with the same one


@dataclass
class Score:
    """One answer compared with its call's labels. Every label is found, lost or missed. The
    quotes are the model's, except in missed: there it's the label's own."""

    found: list[Fact] = field(default_factory=list)
    lost: list[Fact] = field(default_factory=list)  # in the answer, but the quote check dropped it
    missed: list[Fact] = field(default_factory=list)
    extra: list[Fact] = field(default_factory=list)  # passed the check, but is in no label
    stopped: list[Fact] = field(default_factory=list)  # dropped by the check, and in no label
    # Counted as in `dealpilot status`, by quotes: a next step with a date is one fact here, two
    # in the lists above.
    given: int = 0
    reasons: list[str] = field(default_factory=list)  # why the check dropped some of them
    unasked: list[Fact] = field(default_factory=list)  # would fill an empty CRM field unseen
    unasked_extra: list[Fact] = field(default_factory=list)  # ... where the labels differ


def facts(insights: DealInsights) -> list[Fact]:
    """Everything an answer (or a set of labels) says, as single facts."""
    out: list[Fact] = []

    def add(kind: str, value: str, source: Cited[Any], slot: str = "") -> None:
        out.append(Fact(kind, value, source.quote, source.confidence, slot))

    for framework in insights.frameworks:
        add("framework", framework.value, framework)
    if (budget := insights.budget) is not None:
        # "Around thirty thousand" may be given as the lower bound, the upper one or both.
        amounts = sorted({a for a in (budget.value.min_eur, budget.value.max_eur) if a})
        if amounts:
            add("budget", "-".join(map(str, amounts)), budget)
    if (event := insights.compelling_event) is not None:
        add("compelling event", event.value.description, event)
        if event.value.deadline:
            add("deadline", event.value.deadline.isoformat(), event)
    for competitor in insights.competitors:
        add("competitor", competitor.value.strip(), competitor)
    for person in insights.stakeholders:
        if person.value.side != "us":  # the labels list only the customer's people
            add("person", person.value.name, person)
    for step in insights.next_steps:
        add("next step", step.value.action, step)
        if step.value.due_date:
            add("next step date", step.value.due_date.isoformat(), step)
    for pain in insights.pain_points:
        add("pain point", pain.value, pain)
    for objection in insights.objections:
        add("objection", objection.value.summary, objection)
    for slot, summary in insights.meddpicc:
        if summary is not None and slot in WHO:
            add(WHO[slot], summary.value, summary)
        elif summary is not None:
            add("MEDDPICC", summary.value, summary, slot)
    if (stage := insights.stage_suggestion) is not None:
        add(STAGE, stage.value.stage, stage)
    return out


def label_facts(call: LabelledCall) -> list[Fact]:
    return _weeks(call, _unique(facts(call.labels)))


def _weeks(call: LabelledCall, labels: list[Fact]) -> list[Fact]:
    """A date for which someone only said "next week" becomes that week."""
    return [replace(f, value=_week(f.value)) if f.value in call.week_only else f for f in labels]


def score(call: LabelledCall, answer: DealInsights | None, *, min_confidence: float) -> Score:
    """answer: as the model gave it, before the quote check. None: it gave no valid answer.
    min_confidence: from here on, a CRM field fills itself."""
    labels = label_facts(call)
    if answer is None:
        return Score(missed=labels)
    content = call.transcript.content
    names = [p.name for p in call.transcript.participants if p.name]
    names += [person.value.name for person in call.labels.stakeholders]
    said = Said(content, names)
    checked, dropped = verify_evidence(answer, content)
    kept = _unique(facts(checked))
    also_kept = {_key(fact) for fact in kept}  # said twice, once with a good quote
    gone = [fact for fact in _unique(facts(answer)) if _key(fact) not in also_kept]

    found, not_found, extra = _match(labels, kept, said)
    lost, missed, stopped = _match(not_found, gone, said)
    unasked = _fills_itself(checked, min_confidence)
    expected = _weeks(call, _fills_itself(call.labels, 0))  # what the labels would put there
    return Score(
        found=found,
        lost=lost,
        missed=missed,
        extra=extra,
        stopped=stopped,
        given=answer.model_dump_json().count('"quote":'),  # every fact has exactly one
        reasons=[fact.reason for fact in dropped],
        unasked=unasked,
        unasked_extra=_match(expected, unasked, said)[2],
    )


class Said:
    """What was said in a call: which turn does a quote come from, and who does a text name?"""

    def __init__(self, content: str, names: Iterable[str] = ()) -> None:
        parts = {name: _words(name) - _NOT_A_NAME for name in names}
        shared = Counter(part for of_one in parts.values() for part in of_one)
        # "Markus" names nobody in a call with two of them.
        self._people = {p: n for n, of_one in parts.items() for p in of_one if shared[p] == 1}
        self._text = ""
        self._spoken: list[tuple[int, int]] = []  # where each turn's words start and end
        for line in content.split("\n"):  # ingestion writes one line per turn: "Name: words"
            name, _, words = line.partition(": ")
            self._text += f"{normalize(name)}: "
            start = len(self._text)
            self._text += normalize(words)
            self._spoken.append((start, len(self._text)))
            self._text += " "

    def people_in(self, text: str) -> list[str]:
        """Everybody a text names, in that order."""
        words = re.findall(r"\w+", text.lower())
        return [self._people[word] for word in words if word in self._people]

    def turns_of(self, quote: str) -> set[int]:
        """Empty if the quote comes from nowhere. A bare name does, even if it is the name in
        front of a turn: nobody said it."""
        quote = normalize(quote).strip(" \"'")
        if not quote:
            return set()
        hits = [(m.start(), m.end()) for m in re.finditer(re.escape(quote), self._text)]
        if hits:
            return {
                i
                for i, (start, end) in enumerate(self._spoken)
                if any(a < end and b > start for a, b in hits)
            }
        # Not word for word, mostly dropped by the check: the turn with nearly all its words.
        words = _words(quote)
        shares = [
            len(words & _words(self._text[start:end])) / max(len(words), 1)
            for start, end in self._spoken
        ]
        best = max(shares)
        return {shares.index(best)} if best >= NEARLY_ALL else set()


def _match(
    labels: Sequence[Fact], candidates: Sequence[Fact], said: Said
) -> tuple[list[Fact], list[Fact], list[Fact]]:
    """Pair each label with at most one fact: (labels with one, labels without, facts left)."""
    left = list(candidates)
    matched, unmatched = [], []
    for label in labels:
        partner = next((f for f in left if _same(label, f, said)), None)
        if partner is None:
            unmatched.append(label)
        else:
            left.remove(partner)
            matched.append(replace(label, quote=partner.quote))
    return matched, unmatched, left


def _same(label: Fact, fact: Fact, said: Said) -> bool:
    if (label.kind, label.slot) != (fact.kind, fact.slot):
        return False
    same_turn = bool(said.turns_of(label.quote) & said.turns_of(fact.quote))
    if label.kind == "person":
        return _same_name(label.value, fact.value)
    if label.kind == "competitor":
        unnamed = label.value.startswith("Unnamed")  # somebody said "a firm from Bologna"
        return _same_name(label.value, fact.value) or (unnamed and same_turn)
    if label.kind in WHO.values():
        # A label starts with the person it is about ("Peter signs if Noor agrees"), or it names
        # nobody ("our CEO").
        who, named = said.people_in(label.value)[:1], said.people_in(fact.value)
        return any(person in named for person in who) if named else same_turn
    if label.kind in FREE_TEXT:
        return same_turn
    if label.kind in ("deadline", "next step date"):
        return label.value in (fact.value, _week(fact.value))
    return label.value == fact.value


def _same_name(a: str, b: str) -> bool:
    x, y = _words(a) - _NOT_A_NAME, _words(b) - _NOT_A_NAME
    return bool(x and y) and (x <= y or y <= x)


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def _week(day: str) -> str:
    year, week, _ = date.fromisoformat(day).isocalendar()
    return f"{year}-W{week:02}"  # 2026-11-27 -> 2026-W48


def _key(fact: Fact) -> tuple[str, str, str]:
    return fact.kind, fact.slot, fact.value


def _unique(items: Iterable[Fact]) -> list[Fact]:
    """Two next steps on one day are one date; a competitor named twice is one competitor."""
    first: dict[tuple[str, str, str], Fact] = {}
    for fact in items:
        first.setdefault(_key(fact), fact)
    return list(first.values())


def _fills_itself(insights: DealInsights, min_confidence: float) -> list[Fact]:
    """What an empty deal would get from these insights without a person seeing it first. Of all
    next steps, that is only the soonest."""
    unseen: set[tuple[str, str]] = set()
    for change in diff({}, insights):
        kind = FILLS_ITSELF.get(change.field)
        if kind is None:
            continue
        if assess(change, auto_apply_enabled=True, min_confidence=min_confidence).auto_apply:
            values = change.new if isinstance(change.new, list) else [change.new]
            unseen |= {(kind, value) for value in values}
    return [fact for fact in _unique(facts(insights)) if (fact.kind, fact.value) in unseen]
