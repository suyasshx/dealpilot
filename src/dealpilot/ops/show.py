"""How the numbers of ops/status.py are written, on the screen of `dealpilot status` and on the
status page: one place, so the two can't tell different stories."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from dealpilot.ops.status import Backlog, Status

OUTCOMES = {
    "unasked": "filled unasked",
    "approve": "approved",
    "edit": "edited",
    "reject": "rejected",
    "pending": "waiting",
    "conflict": "conflict",
    "superseded": "replaced",
}


@dataclass(frozen=True)
class Table:
    align: str  # one per column: "<" for text, ">" for numbers
    header: Sequence[str]  # the first one names the table
    rows: Sequence[Sequence[str]]


def backlogs(s: Status) -> list[tuple[str, str]]:
    return [
        ("Open jobs", _backlog(s.jobs)),
        ("Changes for HubSpot", _backlog(s.outbox)),
        ("Proposals to decide", _backlog(s.proposals)),
    ]


def jobs_in_trouble(s: Status) -> list[list[str]]:
    """Id, kind, status, age and the first line of the last error."""
    return [
        [job.id[:8], job.kind, job.status, _age(job.age),
         (job.error or "no error yet").splitlines()[0][:90]]
        for job in s.jobs_in_trouble
    ]  # fmt: skip


def tables(s: Status) -> list[Table]:
    models = [
        [_words(m.purpose), m.model, str(m.calls), f"${m.cost_usd:.4f}",
         _seconds(m.median_ms), _seconds(m.p95_ms), str(m.cut_off)]
        for m in s.models
    ]  # fmt: skip
    extractions = [
        [name, str(q.runs), str(q.failed), str(q.kept),
         _share(q.dropped.total(), q.kept + q.dropped.total()),
         ", ".join(f"{n} {_words(reason)}" for reason, n in q.dropped.most_common())]
        for name, q in s.extractions.items()
    ]  # fmt: skip
    decided = [*sorted(s.decisions.items()), ("total", _total(s))] if s.decisions else []
    return [
        Table("<<>>>>>", ["model calls", "", "calls", "cost", "median", "p95", "cut off"], models),
        Table("<>>>><", ["extractions", "runs", "failed", "facts kept", "dropped", "why"],
              extractions),
        Table("<" + ">" * len(OUTCOMES), ["proposals made", *OUTCOMES.values()],
              [[name, *(str(counts[o]) for o in OUTCOMES)] for name, counts in decided]),
    ]  # fmt: skip


def remarks(s: Status) -> list[str]:
    lines = []
    total = _total(s)
    if decided := total["approve"] + total["edit"] + total["reject"]:
        rejected = _share(total["reject"], decided)
        lines.append(f"People rejected {rejected} of the {decided} proposals they decided.")
    lines.append(
        f"Approved in these {s.days} days, but not written, because someone had changed the "
        f"field in HubSpot: {s.crm_conflicts}"
    )
    return lines


def _words(code: str) -> str:
    """too_short -> "too short"."""
    return code.replace("_", " ")


def _total(s: Status) -> Counter[str]:
    return sum(s.decisions.values(), Counter[str]())


def _backlog(b: Backlog) -> str:
    return f"{b.open}, the oldest for {_age(b.oldest)}" if b.oldest else str(b.open)


def _age(span: timedelta) -> str:
    minutes = int(span.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h {minutes % 60}m" if hours < 24 else f"{hours // 24}d {hours % 24}h"


def _seconds(ms: float) -> str:
    return (
        f"{ms / 1000:.1f}s" if ms < 60_000 else f"{int(ms // 60_000)}m {int(ms % 60_000 / 1000)}s"
    )


def _share(part: int, whole: int) -> str:
    return f"{part} ({100 * part / whole:.0f}%)" if whole else str(part)
