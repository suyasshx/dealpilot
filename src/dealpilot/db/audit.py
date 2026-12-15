import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dealpilot.core.logging import correlation_id_var
from dealpilot.db.models import AuditLog


def record(
    session: AsyncSession,
    *,
    actor_type: str,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    actor_id: str | None = None,
    field: str | None = None,
    old: Any = None,
    new: Any = None,
    context: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> None:
    """Add an audit row to the caller's transaction: it commits or rolls back with the change.

    occurred_at defaults to now. Pass it when the change happened elsewhere first, such as an
    edit in HubSpot that arrives later by webhook: conflict checks compare this time with
    the time of a conversation.
    """
    row = AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        field=field,
        old_value=old,
        new_value=new,
        correlation_id=correlation_id_var.get(),
        context=context or {},
    )
    if occurred_at is not None:
        row.occurred_at = occurred_at
    session.add(row)
