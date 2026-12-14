"""approve case version by default

Revision ID: 7b3e9c41d5a2
Revises: 8e4c1a9d2b57
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7b3e9c41d5a2"
down_revision: str | Sequence[str] | None = "8e4c1a9d2b57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "eval_case_version",
        "approval_status",
        existing_type=sa.String(length=32),
        existing_nullable=False,
        server_default="APPROVED",
    )
    op.execute(
        "update eval_case_version set approval_status = 'APPROVED'"
        " where approval_status = 'PENDING'"
    )


def downgrade() -> None:
    op.alter_column(
        "eval_case_version",
        "approval_status",
        existing_type=sa.String(length=32),
        existing_nullable=False,
        server_default="PENDING",
    )
