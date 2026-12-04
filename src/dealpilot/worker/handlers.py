"""Job kind -> handler. The one place that wires business modules into the worker."""

from dealpilot.ingestion.processing import process_raw_event
from dealpilot.ingestion.service import PROCESS_RAW_EVENT
from dealpilot.worker.types import Handler

HANDLERS: dict[str, Handler] = {
    PROCESS_RAW_EVENT: process_raw_event,
}
