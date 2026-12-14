"""outbox relay and HubSpot sync

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNFINISHED = sa.text("status IN ('pending', 'in_flight', 'dead')")
CLAIMABLE = sa.text("status IN ('pending', 'in_flight')")


def _replace_check(name: str, table: str, condition: str) -> None:
    # Hand-written throughout: autogenerate doesn't detect CHECK constraint changes.
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, condition)


def upgrade() -> None:
    """Upgrade schema."""
    # seq orders delivery within a deal. Adding an identity column numbers existing rows.
    op.add_column(
        "outbox", sa.Column("seq", sa.BigInteger(), sa.Identity(always=False), nullable=False)
    )
    op.add_column("outbox", sa.Column("failures", sa.Integer(), server_default="0", nullable=False))
    op.add_column("outbox", sa.Column("locked_by", sa.Text(), nullable=True))
    op.drop_index("ix_outbox_deliverable", table_name="outbox", postgresql_where=CLAIMABLE)
    op.create_index(
        "ix_outbox_unfinished", "outbox", ["aggregate_key", "seq"], postgresql_where=UNFINISHED
    )
    op.create_index(
        "ix_outbox_claimable", "outbox", ["next_attempt_at"], postgresql_where=CLAIMABLE
    )
    _replace_check(
        "ck_outbox_status_valid",
        "outbox",
        "status IN ('pending', 'in_flight', 'delivered', 'dead', 'conflict', 'skipped')",
    )
    # upsert_company was never written: a deal's company is upserted inside the deal's
    # own delivery, so there is no ordering between two aggregates to manage.
    _replace_check(
        "ck_outbox_event_type_valid",
        "outbox",
        "event_type IN ('upsert_deal', 'set_deal_property')",
    )

    op.add_column("crm_sync_log", sa.Column("hubspot_correlation_id", sa.Text(), nullable=True))
    _replace_check(
        "ck_crm_sync_log_outcome_valid",
        "crm_sync_log",
        "outcome IN ('ok', 'retry', 'dead', 'conflict', 'echo_ignored', 'ignored')",
    )
    _replace_check(
        "ck_audit_log_actor_type_valid",
        "audit_log",
        "actor_type IN ('system', 'llm', 'policy', 'human_slack', 'human_crm', 'operator')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    _replace_check(
        "ck_audit_log_actor_type_valid",
        "audit_log",
        "actor_type IN ('system', 'llm', 'policy', 'human_slack', 'human_crm')",
    )
    _replace_check(
        "ck_crm_sync_log_outcome_valid",
        "crm_sync_log",
        "outcome IN ('ok', 'retry', 'dead', 'conflict', 'echo_ignored')",
    )
    op.drop_column("crm_sync_log", "hubspot_correlation_id")
    _replace_check(
        "ck_outbox_event_type_valid",
        "outbox",
        "event_type IN ('upsert_company', 'upsert_deal', 'set_deal_property')",
    )
    _replace_check(
        "ck_outbox_status_valid",
        "outbox",
        "status IN ('pending', 'in_flight', 'delivered', 'dead')",
    )
    op.drop_index("ix_outbox_claimable", table_name="outbox", postgresql_where=CLAIMABLE)
    op.drop_index("ix_outbox_unfinished", table_name="outbox", postgresql_where=UNFINISHED)
    op.create_index(
        "ix_outbox_deliverable",
        "outbox",
        ["aggregate_key", "created_at"],
        postgresql_where=CLAIMABLE,
    )
    op.drop_column("outbox", "locked_by")
    op.drop_column("outbox", "failures")
    op.drop_column("outbox", "seq")
