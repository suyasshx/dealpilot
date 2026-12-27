"""A conversation cut into turns and pieces, so the page can mark the sentences that changes
come from and name the field next to each."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import pairwise

from dealpilot.agents.evidence import locate
from dealpilot.web.views import Change


@dataclass(frozen=True)
class Piece:
    text: str
    proves: tuple[Change, ...] = ()  # the changes this text is the evidence for
    ends: tuple[Change, ...] = ()  # ... of these, the ones whose quote ends here


@dataclass(frozen=True)
class Turn:
    speaker: str  # empty in an email
    ours: bool  # said by one of our own people
    pieces: tuple[Piece, ...]


def cut(
    content: str, kind: str, changes: Sequence[Change], our_people: Collection[str]
) -> list[Turn]:
    """content: Interaction.content, one turn per line ("Speaker: text") for a call."""
    found = zip(changes, locate([c.quote for c in changes], content), strict=True)
    quotes = [(change, *span) for change, span in found if span is not None]
    turns = []
    start = 0
    for line in content.split("\n"):
        end = start + len(line)
        speaker = line.partition(": ")[0] if kind == "call" and ": " in line else ""
        said = start + (len(f"{speaker}: ") if speaker else 0)  # where the words begin
        borders = {p for _, first, last in quotes for p in (first, last) if said < p < end}
        pieces = [
            Piece(
                content[a:b],
                tuple(c for c, first, last in quotes if first <= a and b <= last),
                tuple(c for c, first, last in quotes if a < last <= b),
            )
            for a, b in pairwise(sorted({said, end} | borders))
        ]
        turns.append(Turn(speaker, speaker in our_people, tuple(pieces)))
        start = end + 1
    return turns
