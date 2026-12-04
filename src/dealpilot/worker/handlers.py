"""Job kind -> handler. The one place that wires business modules into the worker.

A factory rather than a constant, so the LLM client is injected: the worker passes the real
Anthropic client, tests pass a fake.
"""

from dealpilot.agents.job import make_extract_handler
from dealpilot.agents.llm import LlmClient
from dealpilot.ingestion.processing import process_raw_event
from dealpilot.worker.kinds import EXTRACT_INTERACTION, PROCESS_RAW_EVENT
from dealpilot.worker.types import Handler


def build_handlers(llm: LlmClient) -> dict[str, Handler]:
    return {
        PROCESS_RAW_EVENT: process_raw_event,
        EXTRACT_INTERACTION: make_extract_handler(llm),
    }
