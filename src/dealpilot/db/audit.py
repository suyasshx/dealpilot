import uuid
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
) -> None:
    """Add an audit row to the caller's transaction: it commits or rolls back with the change."""
    session.add(
        AuditLog(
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
    )
