"""Job kind names. Modules enqueue work for each other by kind, without importing each other."""

PROCESS_RAW_EVENT = "process_raw_event"
EXTRACT_INTERACTION = "extract_interaction"
PROPOSE_CHANGES = "propose_changes"
NOTIFY_REVIEW = "notify_review"
REFRESH_REVIEW = "refresh_review"
PROCESS_HUBSPOT_EVENT = "process_hubspot_event"
