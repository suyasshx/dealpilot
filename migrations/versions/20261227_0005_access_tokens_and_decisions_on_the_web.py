"""access tokens, and decisions made on the web

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-27 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _replace_actor_check(table: str, allowed: str, *, existing_rows: bool = True) -> None:
    # Hand-written: autogenerate doesn't detect CHECK constraint changes.
    # existing_rows=False (NOT VALID): only rows written from now on have to comply.
    name = op.f(f"ck_{table}_actor_type_valid")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(
        name, table, f"actor_type IN ({allowed})", postgresql_not_valid=not existing_rows
    )


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "access_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("token_sha256", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('personal', 'session')", name=op.f("ck_access_tokens_kind_valid")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_access_tokens_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_access_tokens")),
        sa.UniqueConstraint("token_sha256", name=op.f("uq_access_tokens_token_sha256")),
    )
    op.create_index(op.f("ix_access_tokens_user_id"), "access_tokens", ["user_id"], unique=False)
    _replace_actor_check("approvals", "'human_slack', 'human_web', 'policy'")
    _replace_actor_check(
        "audit_log",
        "'system', 'llm', 'human_slack', 'human_web', 'policy', 'human_crm', 'operator'",
    )


def downgrade() -> None:
    """Downgrade schema. What was decided on the web stays as it is: history isn't rewritten, so
    the old, narrower checks come back for new rows only."""
    _replace_actor_check(
        "audit_log",
        "'system', 'llm', 'policy', 'human_slack', 'human_crm', 'operator'",
        existing_rows=False,
    )
    _replace_actor_check("approvals", "'human_slack', 'policy'", existing_rows=False)
    op.drop_index(op.f("ix_access_tokens_user_id"), table_name="access_tokens")
    op.drop_table("access_tokens")
