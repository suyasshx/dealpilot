"""Job kind -> handler. The one place that wires business modules into the worker.

A factory rather than a constant, so clients are injected: the worker passes the real LLM,
Slack and HubSpot clients, tests pass fakes.
"""

from dealpilot.agents.job import make_extract_handler
from dealpilot.agents.llm import LlmClient
from dealpilot.changes.jobs import propose_changes
from dealpilot.documents.jobs import make_draft_follow_up_handler
from dealpilot.hubspot.client import CrmClient
from dealpilot.hubspot.inbound import make_hubspot_handler
from dealpilot.ingestion.processing import process_raw_event
from dealpilot.slack.client import SlackClient
from dealpilot.slack.documents import make_document_handlers
from dealpilot.slack.review import make_review_handlers
from dealpilot.worker.kinds import (
    DRAFT_FOLLOW_UP,
    EXTRACT_INTERACTION,
    NOTIFY_DOCUMENT,
    NOTIFY_REVIEW,
    PROCESS_HUBSPOT_EVENT,
    PROCESS_RAW_EVENT,
    PROPOSE_CHANGES,
    REFRESH_DOCUMENT,
    REFRESH_REVIEW,
)
from dealpilot.worker.types import Handler


def build_handlers(
    llm: LlmClient, slack: SlackClient | None = None, crm: CrmClient | None = None
) -> dict[str, Handler]:
    notify_review, refresh_review = make_review_handlers(slack)
    notify_document, refresh_document = make_document_handlers(slack)
    return {
        PROCESS_RAW_EVENT: process_raw_event,
        EXTRACT_INTERACTION: make_extract_handler(llm),
        PROPOSE_CHANGES: propose_changes,
        NOTIFY_REVIEW: notify_review,
        REFRESH_REVIEW: refresh_review,
        PROCESS_HUBSPOT_EVENT: make_hubspot_handler(crm),
        DRAFT_FOLLOW_UP: make_draft_follow_up_handler(llm),
        NOTIFY_DOCUMENT: notify_document,
        REFRESH_DOCUMENT: refresh_document,
    }
