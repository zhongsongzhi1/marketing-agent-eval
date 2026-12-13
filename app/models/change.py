from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AgentChangeRecord(Base):
    """Agent 侧的版本变更记录，用于变更影响分析和触发回归。"""

    __tablename__ = "agent_change_record"

    __table_args__ = (
        # 变更影响分析按标签包含关系查询 affected_tags
        Index("ix_agent_change_record_tags", "affected_tags", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    change_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    # CREATE / UPDATE / ROLLBACK
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)

    # PROMPT / MODEL / AGENT_WORKFLOW / RULE / PRODUCT_DATA
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)

    old_version: Mapped[str | None] = mapped_column(String(128))

    new_version: Mapped[str | None] = mapped_column(String(128))

    change_description: Mapped[str | None] = mapped_column(Text)

    # 可能影响的测试标签，第一版先用标签匹配做影响范围提示
    affected_tags: Mapped[list | None] = mapped_column(JSONB)

    commit_id: Mapped[str | None] = mapped_column(String(128))

    created_by: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AgentChangeTask(Base):
    """某次变更触发的回归任务关联。"""

    __tablename__ = "agent_change_task"

    __table_args__ = (
        UniqueConstraint("change_id", "task_id", name="uq_agent_change_task_change_task"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    change_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent_change_record.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    task_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_task.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # TRIGGERED / MANUAL
    relation_type: Mapped[str | None] = mapped_column(String(32))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
