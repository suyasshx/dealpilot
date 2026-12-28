"""A conversation cut into turns and pieces, so the page can mark the sentences that changes
come from and set each change next to its words."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import groupby, pairwise

from dealpilot.agents.evidence import locate
from dealpilot.web.views import Change

# A long call is folded where nothing is marked: this many turns stay open around a marked one,
# and it takes this many in a row to be worth a click.
KEEP_OPEN = 4
WORTH_FOLDING = 12


@dataclass(frozen=True)
class Piece:
    text: str
    proves: tuple[Change, ...] = ()  # the changes this text is the evidence for
    ends: tuple[Change, ...] = ()  # ... of these, the ones whose quote ends here


@dataclass(frozen=True)
class Turn:
    speaker: str  # in an email's header "From" or "Subject", in its text empty
    ours: bool  # said by one of our own people
    pieces: tuple[Piece, ...]

    @property
    def notes(self) -> list[Change]:
        """The changes that stand next to this turn: their quote ends in it."""
        return [change for piece in self.pieces for change in piece.ends]


@dataclass(frozen=True)
class Stretch:
    """Turns in a row that are shown the same way."""

    turns: tuple[Turn, ...]
    folded: bool


def cut(
    content: str, kind: str, changes: Sequence[Change], our_people: Collection[str]
) -> list[Turn]:
    """content: Interaction.content. A call has one turn per line, "Speaker: text". An email starts
    with its header, "Subject: text", up to the first empty line."""
    found = zip(changes, locate([c.quote for c in changes], content), strict=True)
    quotes = [(change, *span) for change, span in found if span is not None]
    turns = []
    start = 0
    labelled = True
    for line in content.split("\n"):
        end = start + len(line)
        labelled = labelled and (kind == "call" or line != "")
        speaker = line.partition(": ")[0] if labelled and ": " in line else ""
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


def fold(turns: Sequence[Turn]) -> list[Stretch]:
    """An hour of talking has a dozen marked sentences. Nobody should have to scroll past the
    rest to decide, and the rest is one click away."""
    marked = [i for i, turn in enumerate(turns) if any(piece.proves for piece in turn.pieces)]
    near = {j for i in marked for j in range(i - KEEP_OPEN, i + KEEP_OPEN + 1)}
    stretches = []
    for is_near, group in groupby(enumerate(turns), key=lambda at: at[0] in near):
        some = tuple(turn for _, turn in group)
        # Without any mark there is nothing to get to, so the whole call stays open.
        folded = bool(marked) and not is_near and len(some) >= WORTH_FOLDING
        stretches.append(Stretch(some, folded))
    return stretches
