"""The results as Markdown: for the terminal, and for data/evals/README.md."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import mean, median

from dealpilot.agents.schema import DealInsights
from dealpilot.evals.answers import LabelledCall, SavedAnswer
from dealpilot.evals.scoring import FREE_TEXT, ONE_RIGHT_ANSWER, STAGE, Fact, Score, score

NAMES = {
    "framework": "Frameworks",
    "budget": "Budget",
    "deadline": "Deadline",
    "next step date": "Dates of next steps",
    "competitor": "Competitors",
    "person": "People",
    "economic buyer": "Economic buyer",
    "champion": "Champion",
    "pain point": "Pain points",
    "objection": "Objections",
    "next step": "Next steps",
    "compelling event": "Compelling event",
    "MEDDPICC": "Other MEDDPICC fields",
    STAGE: "Stage (in neither total)",
}
REASONS = {
    "too_short": "the quote has one or two words",
    "not_found": "the quote is not in the call",
    "ellipsis": 'the quote is shortened with "..."',
    "too_long": "the quote is too long",
}


@dataclass(frozen=True)
class Run:
    """One model's answers, scored. Only rounds in which it answered every call."""

    name: str  # model and prompt version, as in `dealpilot status`
    rounds: dict[int, list[Score]]  # by number; one score per call
    answers: list[SavedAnswer]
    min_confidence: float  # from here on, a CRM field fills itself

    def per_round(self, count: Callable[[Score], int]) -> list[int]:
        return [sum(count(s) for s in scores) for scores in self.rounds.values()]


def parsed(answer: SavedAnswer) -> DealInsights | None:
    if answer.status != "succeeded":
        return None
    return DealInsights.model_validate_json(answer.attempts[-1].text or "")


def evaluate(
    calls: Sequence[LabelledCall], answers: Sequence[SavedAnswer], *, min_confidence: float
) -> Run | None:
    """None if no round is complete yet."""
    by_key = {(a.round, a.call): a for a in answers}
    complete = [
        n for n in sorted({a.round for a in answers}) if all((n, c.name) in by_key for c in calls)
    ]
    if not complete:
        return None
    return Run(
        name=f"{answers[0].model} {answers[0].prompt}",
        rounds={
            n: [score(c, parsed(by_key[n, c.name]), min_confidence=min_confidence) for c in calls]
            for n in complete
        },
        answers=[by_key[n, c.name] for n in complete for c in calls],
        min_confidence=min_confidence,
    )


def render(calls: Sequence[LabelledCall], runs: Sequence[Run]) -> str:
    if not runs:
        return "No model has answered every call yet."
    rounds = ", ".join(f"{len(r.rounds)} with {r.name}" for r in runs)
    checked = sum(c.checked for c in calls)
    return "\n".join(
        [
            "# How good is the extraction?",
            "",
            f"{len(calls)} labelled calls. Rounds: {rounds}. Numbers are averages per round, with "
            "the lowest and highest round in brackets.",
            "",
            f"**Labels:** written by Claude Opus 5.5. A person has checked {checked} of "
            f"{len(calls)} calls.",
            "",
            "## Facts found",
            "",
            *_facts_table(runs),
            "",
            "Free text counts as found if its quote comes from the same speaker turn as the "
            "label's quote. What is not in the labels there can still be true. The stage row says "
            "nothing about a model yet: the labels name the stage of the call itself, our prompt "
            "asks for the stage after it.",
            "",
            "## What the quote check costs",
            "",
            *_table(["Per round", *(r.name for r in runs)], _quote_check(runs)),
            "",
            "## Values nobody would have looked at",
            "",
            f"An empty CRM field fills itself if the model's confidence is at least "
            f"{runs[0].min_confidence} (`AUTO_APPLY_MIN_CONFIDENCE`). Of the fields that can do "
            "that, these have a right and a wrong value:",
            "",
            *_table(["Per round", *(r.name for r in runs)], _unasked(runs)),
            "",
            "Each value is compared with the one that the labels would put into the same field. "
            "The CRM has room for one next step, the soonest. So if a model misses that one, the "
            "date of a later step counts as different, although it is a real date from the call.",
            "",
            "## Failures, time and cost",
            "",
            *_table(["", *(r.name for r in runs)], _effort(runs)),
            "",
            "Written by `dealpilot eval report --save` from the raw answers in this folder "
            "(`*.jsonl`). The rules behind the numbers, and how `free_text_reading.csv` checks "
            "them: ADR-010 in docs/DECISIONS.md.",
        ]
    )


def _facts_table(runs: Sequence[Run]) -> list[str]:
    header = ["", "Labels"]
    for run in runs:
        header += [f"{run.name}: found", "not in the labels"]
    rows = []
    for title, kinds in [
        ("**One right answer**", ONE_RIGHT_ANSWER),
        *((NAMES[k], (k,)) for k in ONE_RIGHT_ANSWER),
        ("**Free text**", FREE_TEXT),
        *((NAMES[k], (k,)) for k in FREE_TEXT),
        (NAMES[STAGE], (STAGE,)),
    ]:
        row = [title, str(_labels(runs[0], kinds))]
        for run in runs:
            row += [
                _percent(run.per_round(_count("found", kinds)), _labels(run, kinds)),
                _average(run.per_round(_count("extra", kinds))),
            ]
        rows.append(row)
    return _table(header, rows)


def _quote_check(runs: Sequence[Run]) -> list[list[str]]:
    def found(run: Run, kinds: Sequence[str], *, with_check: bool) -> str:
        parts = ["found"] if with_check else ["found", "lost"]
        return _percent(
            run.per_round(lambda s: sum(_count(part, kinds)(s) for part in parts)),
            _labels(run, kinds),
        )

    def share(run: Run) -> str:
        dropped, given = run.per_round(lambda s: len(s.reasons)), run.per_round(lambda s: s.given)
        shares = [round(100 * d / g) if g else 0 for d, g in zip(dropped, given, strict=True)]
        return _percent(shares, 100)

    rows = _averages(
        runs,
        [
            ("Facts dropped", lambda s: len(s.reasons)),
            *((f"- {text}", _dropped_for(reason)) for reason, text in REASONS.items()),
            ("Labelled facts lost that way", lambda s: len(s.lost)),
        ],
    )
    rows.insert(1, ["- share of all facts", *(share(r) for r in runs)])
    for title, kinds in [("One right answer", ONE_RIGHT_ANSWER), ("Free text", FREE_TEXT)]:
        rows += [
            [f"{title}: found", *(found(r, kinds, with_check=True) for r in runs)],
            [f"{title}: found without it", *(found(r, kinds, with_check=False) for r in runs)],
        ]
    return rows


def _unasked(runs: Sequence[Run]) -> list[list[str]]:
    counts = []
    for title, kinds in [
        ("Frameworks and competitors", ("framework", "competitor")),
        ("Deadlines", ("deadline",)),
        ("Dates of the next step", ("next step date",)),
    ]:
        counts += [
            (title, _count("unasked", kinds)),
            ("- different from the labels", _count("unasked_extra", kinds)),
        ]
    return _averages(runs, counts)


def _effort(runs: Sequence[Run]) -> list[list[str]]:
    def seconds(run: Run) -> str:
        middle = round(median(sum(t.latency_ms for t in a.attempts) for a in run.answers) / 1000)
        return f"{middle // 60} min {middle % 60} s" if middle >= 60 else f"{middle} s"

    def dollars(run: Run) -> str:
        total = sum((t.cost_usd for a in run.answers for t in a.attempts), Decimal(0))
        return f"${total / len(run.answers):.4f}"

    return [
        ["Answers", *(str(len(r.answers)) for r in runs)],
        [
            "- that needed more than one attempt",
            *(str(sum(len(a.attempts) > 1 for a in r.answers)) for r in runs),
        ],
        [
            "- without a valid answer in the end",
            *(str(sum(a.status != "succeeded" for a in r.answers)) for r in runs),
        ],
        ["Time per call (median)", *(seconds(r) for r in runs)],
        ["Cost per call (average)", *(dollars(r) for r in runs)],
    ]


def explain(calls: Sequence[LabelledCall], run: Run, name: str) -> str:
    """Every fact of one call, round by round: what the numbers are made of."""
    position = [c.name for c in calls].index(name)
    lines = []
    for number, scores in run.rounds.items():
        s = scores[position]
        lines.append(f"{run.name}, round {number}")
        for title, found in [
            ("found", s.found),
            ("dropped by the quote check, but in the labels", s.lost),
            ("missed", s.missed),
            ("not in the labels", s.extra),
            ("dropped by the quote check, and not in the labels", s.stopped),
            ("fill the CRM unseen, and differ from the labels", s.unasked_extra),
        ]:
            lines += [f"  {title}:", *(f"    {_line(f)}" for f in found)] if found else []
    return "\n".join(lines)


def _line(fact: Fact) -> str:
    kind = f"{fact.kind} {fact.slot}".strip()
    return f'{kind}: {fact.value}  "{fact.quote}"'


# --- small helpers ------------------------------------------------------------------------


def _count(part: str, kinds: Sequence[str]) -> Callable[[Score], int]:
    return lambda s: sum(f.kind in kinds for f in getattr(s, part))


def _dropped_for(reason: str) -> Callable[[Score], int]:
    return lambda s: s.reasons.count(reason)


def _averages(
    runs: Sequence[Run], counts: Sequence[tuple[str, Callable[[Score], int]]]
) -> list[list[str]]:
    return [[title, *(_average(r.per_round(count)) for r in runs)] for title, count in counts]


def _labels(run: Run, kinds: Sequence[str]) -> int:
    """The same in every round: each label is found, lost or missed."""
    parts = [_count(part, kinds) for part in ("found", "lost", "missed")]
    return run.per_round(lambda s: sum(part(s) for part in parts))[0]


def _percent(counts: Sequence[int], of: int) -> str:
    if of == 0:
        return "-"
    shares = [round(100 * n / of) for n in counts]
    spread = f" ({min(shares)}-{max(shares)})" if len(shares) > 1 else ""
    return f"{round(100 * mean(counts) / of)}%{spread}"


def _average(counts: Sequence[int]) -> str:
    spread = f" ({min(counts)}-{max(counts)})" if len(counts) > 1 else ""
    return f"{mean(counts):.1f}".removesuffix(".0") + spread


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    align = ["---", *("--:" for _ in header[1:])]
    return [f"| {' | '.join(row)} |" for row in (header, align, *rows)]
