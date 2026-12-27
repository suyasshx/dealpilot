"""Check every evidence quote against the transcript; drop facts whose quote isn't there.

This is the main guard against hallucination: the model may only assert what it can
point to. Matching is deliberately strict - one contiguous excerpt - and only forgives
differences a human reader would not call a misquote: letter case, runs of whitespace,
typographic quotes/dashes, and a leading speaker label.

A fact that fails is removed (list item) or set to null (single field) and reported in
`dropped`, which is stored with the extraction so the eval can measure how often it happens.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from dealpilot.agents.schema import DealInsights

MIN_QUOTE_WORDS = 3  # "yes", "okay" or a bare name would match and prove nothing
MAX_QUOTE_CHARS = 400  # a quote should point at evidence, not copy half the transcript

# Typographic characters that ASR output and the model use interchangeably with ASCII.
_SINGLE_QUOTES = (0x2018, 0x2019, 0x201A, 0x201B)
_DOUBLE_QUOTES = (0x201C, 0x201D, 0x201E, 0x201F)
_DASHES = (0x2013, 0x2014, 0x2212)  # en dash, em dash, minus sign
_CHAR_MAP = str.maketrans(
    {chr(c): "'" for c in _SINGLE_QUOTES}
    | {chr(c): '"' for c in _DOUBLE_QUOTES}
    | {chr(c): "-" for c in _DASHES}
    | {chr(0x00A0): " "}  # no-break space
)
_ELLIPSIS = chr(0x2026)
_WHITESPACE = re.compile(r"\s+")
_SPEAKER_PREFIX = re.compile(r"^[^:\n]{1,60}:\s+")
_SURROUNDING = " \"'"


@dataclass(frozen=True)
class DroppedFact:
    path: str
    quote: str
    reason: str  # too_short | too_long | ellipsis | not_found

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "quote": self.quote, "reason": self.reason}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_CHAR_MAP).lower()
    return _WHITESPACE.sub(" ", text).strip()


def check_quote(quote: str, normalized_transcript: str) -> str | None:
    """Return None if the quote is valid evidence, else the reason it isn't."""
    cleaned = normalize(quote).strip(_SURROUNDING)
    if "..." in cleaned or _ELLIPSIS in quote:
        return "ellipsis"  # stitched fragments are a paraphrase in disguise
    if len(cleaned.split()) < MIN_QUOTE_WORDS:
        return "too_short"
    if len(cleaned) > MAX_QUOTE_CHARS:
        return "too_long"
    if cleaned in normalized_transcript:
        return None
    without_label = _SPEAKER_PREFIX.sub("", cleaned)
    if without_label != cleaned and len(without_label.split()) >= MIN_QUOTE_WORDS:
        return None if without_label in normalized_transcript else "not_found"
    return "not_found"


def locate(quotes: Sequence[str], transcript: str) -> list[tuple[int, int] | None]:
    """Where each quote stands in the original text (start, end), so that a page can mark it.
    check_quote() compares normalized text; this keeps track of where every character of that
    came from. None: not found, for the rare text that only matches as a whole."""
    plain_of = {char: normalize(char) or " " for char in set(transcript)}
    plain: list[str] = []
    origin: list[int] = []  # plain[i] was made from transcript[origin[i]]
    for i, char in enumerate(transcript):
        for c in plain_of[char]:
            if c != " " or (plain and plain[-1] != " "):  # a run of whitespace counts as one
                plain.append(c)
                origin.append(i)
    text = "".join(plain)

    def find(quote: str) -> tuple[int, int] | None:
        cleaned = normalize(quote).strip(_SURROUNDING)
        for wanted in (cleaned, _SPEAKER_PREFIX.sub("", cleaned)):
            if wanted and (start := text.find(wanted)) >= 0:
                return origin[start], origin[start + len(wanted) - 1] + 1
        return None

    return [find(quote) for quote in quotes]


def _is_cited(node: Any) -> bool:
    return isinstance(node, dict) and set(node) == {"value", "confidence", "quote"}


def _walk(node: Any, path: str, transcript: str, dropped: list[DroppedFact]) -> Any:
    """Return the node with unsupported facts removed. Cited facts aren't nested in each
    other, so once a Cited node passes, its value is kept as is."""
    if _is_cited(node):
        reason = check_quote(node["quote"], transcript)
        if reason is not None:
            dropped.append(DroppedFact(path, node["quote"], reason))
            return None
        return node
    if isinstance(node, dict):
        return {
            k: _walk(v, f"{path}.{k}" if path else k, transcript, dropped) for k, v in node.items()
        }
    if isinstance(node, list):
        kept = (_walk(item, f"{path}[{i}]", transcript, dropped) for i, item in enumerate(node))
        return [item for item in kept if item is not None]
    return node


def verify_evidence(
    insights: DealInsights, transcript: str
) -> tuple[DealInsights, list[DroppedFact]]:
    dropped: list[DroppedFact] = []
    cleaned = _walk(insights.model_dump(mode="json"), "", normalize(transcript), dropped)
    return DealInsights.model_validate(cleaned), dropped
