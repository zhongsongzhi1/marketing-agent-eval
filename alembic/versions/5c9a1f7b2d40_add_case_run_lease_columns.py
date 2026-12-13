"""add case run lease columns

Revision ID: 5c9a1f7b2d40
Revises: b0b894ec4cc2
Create Date: 2026-12-13

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c9a1f7b2d40"
down_revision: str | Sequence[str] | None = "b0b894ec4cc2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "eval_case_run", sa.Column("locked_by", sa.String(length=128), nullable=True)
    )
    op.add_column(
        "eval_case_run",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "eval_case_run",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_eval_case_run_status_lease",
        "eval_case_run",
        ["run_status", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_eval_case_run_status_lease", table_name="eval_case_run")
    op.drop_column("eval_case_run", "heartbeat_at")
    op.drop_column("eval_case_run", "lease_expires_at")
    op.drop_column("eval_case_run", "locked_by")
