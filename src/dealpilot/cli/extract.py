"""Extraction commands.

dealpilot extract file data/synthetic/fixtures/brandt_discovery_call.json
    Run the extractor on one webhook payload file, no database. Prints the insights,
    dropped facts and cost. Calls the Claude API (costs money).
dealpilot extract requeue <interaction-id>
    Queue a new extraction for an interaction (e.g. after a prompt change). It is
    stored as the next version; earlier versions are kept.
"""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Annotated

import anthropic
import httpx
import typer

from dealpilot.agents.clients import build_llm_client
from dealpilot.agents.extractor import Extractor, Participant, TranscriptInput
from dealpilot.agents.llm import LlmPermanentError
from dealpilot.agents.prompts import load_prompt
from dealpilot.core.config import Settings, get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.core.logging import new_correlation_id
from dealpilot.db.models import Interaction
from dealpilot.ingestion.processing import parse_raw_event
from dealpilot.worker.kinds import EXTRACT_INTERACTION
from dealpilot.worker.queue import enqueue

app = typer.Typer(help="Run or re-run deal extraction.")

SOURCES = {"call.completed": "call_recorder", "email.message": "email"}


def input_from_payload_file(path: Path, settings: Settings) -> TranscriptInput:
    body = path.read_bytes()
    draft = parse_raw_event(SOURCES[json.loads(body)["event_type"]], body)
    internal = settings.internal_email_domains
    return TranscriptInput(
        kind=draft.kind,
        title=draft.title,
        occurred_at=draft.occurred_at,
        participants=tuple(
            Participant(p.name, p.email, p.domain in internal) for p in draft.participants
        ),
        content=draft.content,
    )


@app.command("file")
def extract_file(
    path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    out: Annotated[Path | None, typer.Option(help="Also write the insights JSON here.")] = None,
) -> None:
    """Extract one webhook payload file (no database), with the configured LLM provider."""
    settings = get_settings()
    extractor = Extractor(
        build_llm_client(settings),
        settings,
        load_prompt(settings.extraction_prompt_version),
    )
    try:
        outcome = asyncio.run(extractor.extract(input_from_payload_file(path, settings)))
    except (LlmPermanentError, httpx.HTTPError, anthropic.APIError) as exc:
        # Rejected request, model server down or too slow: a message, not a traceback.
        typer.echo(f"{settings.llm_provider} call failed ({type(exc).__name__}): {exc}", err=True)
        raise typer.Exit(code=2) from None

    insights = outcome.insights.model_dump(mode="json") if outcome.insights else None
    if insights is not None:
        typer.echo(json.dumps(insights, indent=2, ensure_ascii=False))
    for d in outcome.dropped:
        typer.echo(f"dropped {d.path}: {d.reason}: {d.quote!r}", err=True)
    usage = outcome.usage
    typer.echo(
        f"\nstatus={outcome.status} model={outcome.model} prompt={outcome.prompt_version} "
        f"calls={len(outcome.calls)} input_tokens={usage.input_tokens} "
        f"cache_read={usage.cache_read_input_tokens} output_tokens={usage.output_tokens} "
        f"cost=${outcome.cost_usd} latency={outcome.latency_ms}ms"
        + (f"\nerror: {outcome.error}" if outcome.error else ""),
        err=True,
    )
    if out is not None and insights is not None:
        out.write_text(json.dumps(insights, indent=2, ensure_ascii=False), encoding="utf-8")
    raise typer.Exit(code=0 if outcome.status == "succeeded" else 1)


async def _requeue(interaction_id: uuid.UUID) -> uuid.UUID | None:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session, session.begin():
            if await session.get(Interaction, interaction_id) is None:
                raise typer.BadParameter(f"interaction {interaction_id} not found")
            return await enqueue(
                session,
                kind=EXTRACT_INTERACTION,
                payload={"interaction_id": str(interaction_id)},
                correlation_id=new_correlation_id(),
                max_attempts=settings.job_max_attempts,
            )
    finally:
        await engine.dispose()


@app.command()
def requeue(interaction_id: uuid.UUID) -> None:
    """Queue a new extraction for a stored interaction; it becomes the next version."""
    job_id = asyncio.run(_requeue(interaction_id))
    typer.echo(f"queued extraction job {job_id}")
