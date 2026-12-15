"""HubSpot webhook events: their shape, and how one is stored exactly once.

HubSpot posts a JSON array of up to 100 events. It retries failed deliveries (up to 10 times
over 24 hours), doesn't guarantee order, may deliver an event twice, and says eventId "is not
guaranteed to be unique". So:

- Each event is stored as its own raw_events row: a retry may batch events differently, and
  per-event rows deduplicate either way. (The signature covers the whole batch, so a stored
  event can't be re-verified later: an exception to ADR-002, see ADR-007.)
- The idempotency key combines portal, type, object, property, occurredAt and eventId.
- attemptNumber is removed before storing: a retry differs only in that field, and the same
  key with a different body would be refused as a reused key.
"""

import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter

DEALS_OBJECT_TYPE_ID = "0-3"


class HubSpotEvent(BaseModel):
    """One webhook event. Field names are HubSpot's; unknown fields are kept."""

    model_config = ConfigDict(extra="allow")

    eventId: int | str
    portalId: int
    appId: int | None = None
    objectId: int | str
    occurredAt: int  # milliseconds
    # The docs name it subscriptionType in the field table and eventType in an example.
    subscriptionType: str | None = None
    eventType: str | None = None
    objectTypeId: str | None = None  # new-style object.* events only
    propertyName: str | None = None
    propertyValue: str | None = None
    changeSource: str | None = None
    sourceId: str | None = None  # e.g. "userId:864745280" for a person's edit
    attemptNumber: int | None = None

    @property
    def type(self) -> str:
        return self.subscriptionType or self.eventType or ""

    @property
    def is_deal_property_change(self) -> bool:
        return self.propertyName is not None and (
            self.type == "deal.propertyChange"
            or (self.type == "object.propertyChange" and self.objectTypeId == DEALS_OBJECT_TYPE_ID)
        )

    @property
    def is_our_own_write(self) -> bool:
        """The app that receives this event also made the change. HubSpot doesn't document
        sourceId, so use this only to save work, never to decide what an edit is."""
        return self.appId is not None and self.sourceId == str(self.appId)

    @property
    def occurred(self) -> datetime:
        return datetime.fromtimestamp(self.occurredAt / 1000, tz=UTC)

    def key(self) -> str:
        return (
            f"{self.portalId}:{self.type}:{self.objectId}:{self.propertyName or '-'}"
            f":{self.occurredAt}:{self.eventId}"
        )


_BATCH = TypeAdapter(list[dict[str, Any]])


def parse_batch(body: bytes) -> list[tuple[HubSpotEvent, bytes]]:
    """Validate a webhook body; return each event with the bytes to store for it.

    Raises ValueError (pydantic's ValidationError is one) if the body is not a JSON array
    of events.
    """
    out: list[tuple[HubSpotEvent, bytes]] = []
    for item in _BATCH.validate_json(body):
        event = HubSpotEvent.model_validate(item)
        stored = {k: v for k, v in item.items() if k != "attemptNumber"}
        out.append((event, json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()))
    return out
