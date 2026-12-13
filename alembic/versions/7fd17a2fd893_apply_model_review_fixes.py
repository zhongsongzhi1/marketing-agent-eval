"""apply model review fixes

Revision ID: 7fd17a2fd893
Revises: 9ecd4242e3f2
Create Date: 2026-12-13 10:24:50.979688

按《14数据库模型评审》第一步执行：
1. eval_result.case_run_id 外键 CASCADE -> SET NULL，删除任务不再抹掉评测证据
2. eval_task.config_snapshot 设为 NOT NULL，强制任务固定完整配置
3. 补约束：结果幂等、结果至少有一个归属、问题至少有一个来源、评测结果与问题一对一
4. 补聚合与 JSONB 匹配索引
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '7fd17a2fd893'
down_revision: Union[str, Sequence[str], None] = '9ecd4242e3f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        'ix_agent_change_record_tags',
        'agent_change_record',
        ['affected_tags'],
        unique=False,
        postgresql_using='gin',
    )
    op.create_index(
        'ix_eval_case_run_task_status', 'eval_case_run', ['task_id', 'run_status'], unique=False
    )
    op.create_index(
        'ix_eval_issue_status_severity', 'eval_issue', ['status', 'severity'], unique=False
    )
    op.drop_index(op.f('ix_eval_issue_source_eval_result_id'), table_name='eval_issue')
    op.create_unique_constraint(
        'uq_eval_issue_source_eval_result_id', 'eval_issue', ['source_eval_result_id']
    )
    op.create_index(
        'ix_eval_result_metric_status', 'eval_result', ['metric_name', 'status'], unique=False
    )
    op.create_unique_constraint(
        'uq_eval_result_case_agent_metric',
        'eval_result',
        ['case_run_id', 'agent_run_id', 'metric_name', 'evaluator_version'],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(op.f('fk_eval_result_case_run_id'), 'eval_result', type_='foreignkey')
    op.create_foreign_key(
        'fk_eval_result_case_run_id',
        'eval_result',
        'eval_case_run',
        ['case_run_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.alter_column(
        'eval_task',
        'config_snapshot',
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )

    # CHECK 约束无法由 autogenerate 生成，手工补充
    op.create_check_constraint(
        'ck_eval_result_has_owner',
        'eval_result',
        'case_run_id IS NOT NULL OR agent_run_id IS NOT NULL',
    )
    op.create_check_constraint(
        'ck_eval_issue_has_source',
        'eval_issue',
        'source_run_id IS NOT NULL OR source_case_run_id IS NOT NULL'
        ' OR source_eval_result_id IS NOT NULL',
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_eval_issue_has_source', 'eval_issue', type_='check')
    op.drop_constraint('ck_eval_result_has_owner', 'eval_result', type_='check')

    op.alter_column(
        'eval_task',
        'config_snapshot',
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=True,
        server_default=None,
    )
    op.drop_constraint('fk_eval_result_case_run_id', 'eval_result', type_='foreignkey')
    op.create_foreign_key(
        op.f('fk_eval_result_case_run_id'),
        'eval_result',
        'eval_case_run',
        ['case_run_id'],
        ['id'],
        ondelete='CASCADE',
    )
    op.drop_constraint('uq_eval_result_case_agent_metric', 'eval_result', type_='unique')
    op.drop_index('ix_eval_result_metric_status', table_name='eval_result')
    op.drop_constraint('uq_eval_issue_source_eval_result_id', 'eval_issue', type_='unique')
    op.create_index(
        op.f('ix_eval_issue_source_eval_result_id'),
        'eval_issue',
        ['source_eval_result_id'],
        unique=False,
    )
    op.drop_index('ix_eval_issue_status_severity', table_name='eval_issue')
    op.drop_index('ix_eval_case_run_task_status', table_name='eval_case_run')
    op.drop_index('ix_agent_change_record_tags', table_name='agent_change_record')
