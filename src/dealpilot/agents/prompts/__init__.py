"""Versioned prompts. A prompt file is never edited once used: a change is a new file
(extract_v2.md), so every stored extraction can name the exact text that produced it."""

from dataclasses import dataclass
from importlib.resources import files


@dataclass(frozen=True)
class Prompt:
    version: str  # e.g. "extract.v1"
    text: str


def load_prompt(version: str) -> Prompt:
    name, _, number = version.partition(".")
    resource = files(__package__).joinpath(f"{name}_{number}.md")
    if not resource.is_file():
        raise ValueError(f"unknown prompt version {version!r}")
    return Prompt(version=version, text=resource.read_text(encoding="utf-8"))
