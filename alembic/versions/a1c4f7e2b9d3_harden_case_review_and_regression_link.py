"""harden case review audit and regression link uniqueness

Revision ID: a1c4f7e2b9d3
Revises: 7b3e9c41d5a2
Create Date: 2026-12-14

说明：审核留痕列不回填历史数据；历史审核人无法还原，保持为空。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c4f7e2b9d3"
down_revision: str | Sequence[str] | None = "7b3e9c41d5a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "eval_case_version", sa.Column("approved_by", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "eval_case_version",
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 建唯一索引前先清理历史上可能存在的重复回归关联，保留最早一条
    op.execute(
        "delete from eval_issue_case a using eval_issue_case b"
        " where a.relation_type = 'REGRESSION_CASE'"
        " and b.relation_type = 'REGRESSION_CASE'"
        " and a.issue_id = b.issue_id and a.id > b.id"
    )
    op.create_index(
        "uq_eval_issue_case_regression_issue",
        "eval_issue_case",
        ["issue_id"],
        unique=True,
        postgresql_where=sa.text("relation_type = 'REGRESSION_CASE'"),
    )


def downgrade() -> None:
    op.drop_index("uq_eval_issue_case_regression_issue", table_name="eval_issue_case")
    op.drop_column("eval_case_version", "approved_at")
    op.drop_column("eval_case_version", "approved_by")
