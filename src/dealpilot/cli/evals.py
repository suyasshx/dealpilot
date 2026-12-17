"""Measure the extraction against the labelled calls in data/synthetic/gold/.

dealpilot eval run ollama       ask the local model (free, but minutes per call)
dealpilot eval run anthropic    ask Claude (costs money, stops at --max-usd)
dealpilot eval report           score the saved answers again, without a model
dealpilot eval explain CALL     what was found, missed and dropped in one call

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
from dealpilot.evals import report as results
from dealpilot.evals.answers import (
    LabelledCall,
    answers_file,
    ask_missing,
    is_checked,
    load_answers,
)

app = typer.Typer(help="Measure the extraction against the labelled calls.", no_args_is_help=True)

DATA = Path(__file__).resolve().parents[3] / "data"
ANSWERS = DATA / "evals"


def load_calls(settings: Settings) -> list[LabelledCall]:
    calls = []
    folder = DATA / "synthetic" / "gold"
    for path in sorted(folder.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        calls.append(
            LabelledCall(
                name=path.stem,
                transcript=input_from_payload_file(DATA.parent / doc["source"], settings),
                labels=DealInsights.model_validate(doc["insights"]),
                checked=is_checked(doc),
                week_only=tuple(doc.get("week_only", ())),
            )
        )
    if not calls:
        raise SystemExit(f"no labelled calls in {folder}")
    return calls


@app.command()
def run(
    provider: Annotated[Literal["ollama", "anthropic"], typer.Argument()],
    rounds: Annotated[
        int, typer.Option(min=1, help="Answers per call. They differ, so one says little.")
    ] = 3,
    max_usd: Annotated[float, typer.Option(min=0, help="Stop before this.")] = 0.50,
) -> None:
    """Ask the model for every answer that is still missing."""
    settings = get_settings().model_copy(update={"llm_provider": provider})
    calls = load_calls(settings)
    path = answers_file(ANSWERS, settings)
    typer.echo(f"{settings.llm_model} -> {path}")
    try:
        complete = asyncio.run(
            ask_missing(
                calls,
                # A request that the SDK repeats by itself could be paid for twice, unseen.
                build_llm_client(settings, sdk_retries=0),
                settings,
                path,
                rounds=rounds,
                max_usd=Decimal(str(max_usd)),
                say=typer.echo,
            )
        )
    except LlmPermanentError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if not complete:
        typer.echo("Some answers are missing. Run the same command again to ask for them.")
    typer.echo("\n" + results.render(calls, load_runs(calls, settings)))
    raise typer.Exit(code=0 if complete else 1)


def load_runs(calls: list[LabelledCall], settings: Settings) -> list[results.Run]:
    """Every model with at least one complete round in data/evals/."""
    threshold = settings.auto_apply_min_confidence
    runs = (
        results.evaluate(calls, load_answers(path), min_confidence=threshold)
        for path in sorted(ANSWERS.glob("*.jsonl"))
    )
    return [run for run in runs if run is not None]


@app.command()
def report(
    save: Annotated[bool, typer.Option("--save", help="Write data/evals/README.md.")] = False,
) -> None:
    """Score the saved answers. Asks no model."""
    settings = get_settings()
    calls = load_calls(settings)
    text = results.render(calls, load_runs(calls, settings))
    typer.echo(text)
    if save:
        (ANSWERS / "README.md").write_text(f"{text}\n", encoding="utf-8", newline="\n")


@app.command()
def explain(
    call: Annotated[str, typer.Argument(help="Its file name without .json.")],
) -> None:
    """Show every fact of one call: found, missed, dropped, or not in the labels."""
    settings = get_settings()
    calls = load_calls(settings)
    if call not in [c.name for c in calls]:
        raise typer.BadParameter(f"use one of: {', '.join(c.name for c in calls)}")
    for run_ in load_runs(calls, settings):
        typer.echo(results.explain(calls, run_, call))
