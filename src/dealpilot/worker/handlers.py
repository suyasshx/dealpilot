"""Job kind -> handler. The one place that wires business modules into the worker.

A factory rather than a constant, so clients are injected: the worker passes the real LLM,
Slack and HubSpot clients, tests pass fakes.
"""

from dealpilot.agents.job import make_extract_handler
from dealpilot.agents.llm import LlmClient
from dealpilot.changes.jobs import propose_changes
from dealpilot.hubspot.client import CrmClient
from dealpilot.hubspot.inbound import make_hubspot_handler
from dealpilot.ingestion.processing import process_raw_event
from dealpilot.slack.client import SlackClient
from dealpilot.slack.review import make_review_handlers
from dealpilot.worker.kinds import (
    EXTRACT_INTERACTION,
    NOTIFY_REVIEW,
    PROCESS_HUBSPOT_EVENT,
    PROCESS_RAW_EVENT,
    PROPOSE_CHANGES,
    REFRESH_REVIEW,
)
from dealpilot.worker.types import Handler


def build_handlers(
    llm: LlmClient, slack: SlackClient | None = None, crm: CrmClient | None = None
) -> dict[str, Handler]:
    notify_review, refresh_review = make_review_handlers(slack)
    return {
        PROCESS_RAW_EVENT: process_raw_event,
        EXTRACT_INTERACTION: make_extract_handler(llm),
        PROPOSE_CHANGES: propose_changes,
        NOTIFY_REVIEW: notify_review,
        REFRESH_REVIEW: refresh_review,
        PROCESS_HUBSPOT_EVENT: make_hubspot_handler(crm),
    }
