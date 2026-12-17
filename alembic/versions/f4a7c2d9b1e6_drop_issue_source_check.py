"""drop eval_issue source check constraint

Revision ID: f4a7c2d9b1e6
Revises: a1c4f7e2b9d3
Create Date: 2026-12-17

来源完整性改由 issue_service.create_issue 在创建时校验；
允许来源运行/结果被删除后问题继续保留（外键 ON DELETE SET NULL），
避免清理历史运行因 ck_eval_issue_has_source 失败。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f4a7c2d9b1e6"
down_revision: str | Sequence[str] | None = "a1c4f7e2b9d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_eval_issue_has_source", "eval_issue", type_="check")


def downgrade() -> None:
    # 若已存在来源全部为空的历史问题，恢复约束会失败，需先修正或删除这些记录
    op.create_check_constraint(
        "ck_eval_issue_has_source",
        "eval_issue",
        "source_run_id IS NOT NULL OR source_case_run_id IS NOT NULL"
        " OR source_eval_result_id IS NOT NULL",
    )
