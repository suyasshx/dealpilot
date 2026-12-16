"""Measure the extraction against the labelled calls in data/synthetic/gold/.

dealpilot eval run ollama       ask the local model (free, but minutes per call)
dealpilot eval run anthropic    ask Claude (costs money, stops at --max-usd)

A run saves every answer in data/evals/ and skips the ones that are already there, so it can
be stopped and started again at any time.
"""

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import typer

from dealpilot.agents.clients import build_llm_client
from dealpilot.agents.llm import LlmPermanentError
from dealpilot.agents.schema import DealInsights
from dealpilot.cli.extract import input_from_payload_file
from dealpilot.core.config import Settings, get_settings
from dealpilot.evals.answers import LabelledCall, answers_file, ask_missing

app = typer.Typer(help="Measure the extraction against the labelled calls.", no_args_is_help=True)

DATA = Path(__file__).resolve().parents[3] / "data"
ANSWERS = DATA / "evals"


def load_calls(settings: Settings) -> list[LabelledCall]:
    calls = []
    for path in sorted((DATA / "synthetic" / "gold").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        calls.append(
            LabelledCall(
                name=path.stem,
                transcript=input_from_payload_file(DATA.parent / doc["source"], settings),
                labels=DealInsights.model_validate(doc["insights"]),
                checked="not human-reviewed" not in doc["annotator"],
            )
        )
    return calls


@app.command()
def run(
    provider: Annotated[Literal["ollama", "anthropic"], typer.Argument()],
    rounds: Annotated[
        int, typer.Option(help="Answers per call. They differ, so one says little.")
    ] = 3,
    max_usd: Annotated[Decimal, typer.Option(parser=Decimal, help="Stop before this.")] = Decimal(
        "0.50"
    ),
) -> None:
    """Ask the model for every answer that is still missing."""
    settings = get_settings().model_copy(update={"llm_provider": provider})
    path = answers_file(ANSWERS, settings)
    typer.echo(f"{settings.llm_model} -> {path}")
    try:
        complete = asyncio.run(
            ask_missing(
                load_calls(settings),
                build_llm_client(settings),
                settings,
                path,
                rounds=rounds,
                max_usd=max_usd,
                say=typer.echo,
            )
        )
    except LlmPermanentError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if not complete:
        typer.echo("Some answers are missing. Run the same command again to ask for them.")
        raise typer.Exit(code=1)
