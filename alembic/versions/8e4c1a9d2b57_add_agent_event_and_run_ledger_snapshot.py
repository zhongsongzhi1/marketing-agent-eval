"""add agent event ledger and run snapshot columns

Revision ID: 8e4c1a9d2b57
Revises: 5c9a1f7b2d40
Create Date: 2026-12-13

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "8e4c1a9d2b57"
down_revision: str | Sequence[str] | None = "5c9a1f7b2d40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.add_column(
        "agent_run", sa.Column("ledger_hash", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "agent_run", sa.Column("prompt_hash", sa.String(length=64), nullable=True)
    )
    op.add_column("agent_run", sa.Column("prompt_content", sa.Text(), nullable=True))
    op.add_column("agent_run", sa.Column("rag_context", JSONB, nullable=True))
    op.add_column("agent_run", sa.Column("tool_responses", JSONB, nullable=True))
    op.create_table(
        "agent_event",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_run_id", sa.BigInteger(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("node_name", sa.String(length=128), nullable=True),
        sa.Column("tool_name", sa.String(length=128), nullable=True),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["agent_run_id"],
            ["agent_run.id"],
            name="fk_agent_event_agent_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "agent_run_id", "sequence", name="uq_agent_event_run_sequence"
        ),
    )
    op.create_index(
        "ix_agent_event_agent_run_id", "agent_event", ["agent_run_id"], unique=False
    )
    op.create_index(
        "ix_agent_event_run_type",
        "agent_event",
        ["agent_run_id", "event_type"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_agent_event_run_type", table_name="agent_event")
    op.drop_index("ix_agent_event_agent_run_id", table_name="agent_event")
    op.drop_table("agent_event")
    for column in (
        "tool_responses",
        "rag_context",
        "prompt_content",
        "prompt_hash",
        "ledger_hash",
    ):
        op.drop_column("agent_run", column)
