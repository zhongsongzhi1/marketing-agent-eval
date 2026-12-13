from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EvalTask(Base):
    """一次完整的评测任务，固定本次评测使用的 Agent/Prompt/模型/规则版本。"""

    __tablename__ = "eval_task"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    task_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    task_name: Mapped[str] = mapped_column(String(128), nullable=False)

    # OFFLINE / ONLINE / REGRESSION
    evaluation_mode: Mapped[str] = mapped_column(String(32), nullable=False)

    # PENDING / RUNNING / SUCCESS / FAILED / CANCELLED
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING"
    )

    agent_version: Mapped[str | None] = mapped_column(String(64))

    workflow_commit: Mapped[str | None] = mapped_column(String(128))

    prompt_version: Mapped[str | None] = mapped_column(String(64))

    model_version: Mapped[str | None] = mapped_column(String(128))

    rule_version: Mapped[str | None] = mapped_column(String(64))

    evaluator_version: Mapped[str | None] = mapped_column(String(64))

    # 本次任务完整配置快照（agent / prompt / model / rule / evaluator 及内容哈希）
    config_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    total_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    success_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # Agent 执行失败数量
    failed_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # 评测通过数量
    passed_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # PASSED / BLOCKED
    gate_status: Mapped[str | None] = mapped_column(String(32))

    created_by: Mapped[str | None] = mapped_column(String(64))

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalTaskDataset(Base):
    """任务与数据集版本的关联，一个任务可以同时使用多个数据集。"""

    __tablename__ = "eval_task_dataset"

    __table_args__ = (
        UniqueConstraint(
            "task_id", "dataset_version_id", name="uq_eval_task_dataset_task_version"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    task_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_task.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    dataset_version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_dataset_version.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    # 本次从该数据集版本纳入执行的用例数量
    case_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalCaseRun(Base):
    """某条用例在某个评测任务中的一次执行尝试，执行成功不等于评测通过。"""

    __tablename__ = "eval_case_run"

    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "case_version_id",
            "attempt_no",
            name="uq_eval_case_run_task_case_attempt",
        ),
        Index("ix_eval_case_run_task_status", "task_id", "run_status"),
        # 队列领取与租约回收的扫描索引
        Index("ix_eval_case_run_status_lease", "run_status", "lease_expires_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    task_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_task.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    case_version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_case_version.id"),
        nullable=False,
        index=True,
    )

    # 第几次执行尝试，自动重试时递增，不覆盖历史记录
    attempt_no: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    # PENDING / RUNNING / SUCCESS / FAILED / TIMEOUT / CANCELLED
    run_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING"
    )

    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # 租约：Worker 领取后填写，超时未续租视为实例失联，允许其他实例重投
    locked_by: Mapped[str | None] = mapped_column(String(128))

    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    input_data: Mapped[dict | None] = mapped_column(JSONB)

    output_data: Mapped[dict | None] = mapped_column(JSONB)

    # 实际使用的产品快照，快照删除后置空但执行记录保留
    product_snapshot_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_product_snapshot.id",
            ondelete="SET NULL",
            name="fk_eval_case_run_product_snapshot_id",
        ),
        index=True,
    )

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    duration_ms: Mapped[int | None] = mapped_column(BigInteger)

    error_code: Mapped[str | None] = mapped_column(String(64))

    error_message: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
