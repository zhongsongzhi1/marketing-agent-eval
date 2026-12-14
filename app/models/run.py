from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AgentRun(Base):
    """Agent 自身的一次实际运行记录，离线评测、线上运行、历史回放共用。"""

    __tablename__ = "agent_run"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    run_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    # 线上运行时为空；离线评测/变更回归时关联对应 Case Run
    case_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_case_run.id",
            ondelete="SET NULL",
            name="fk_agent_run_case_run_id",
        ),
        index=True,
    )

    # 历史回放时指向被回放的原始运行
    source_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "agent_run.id",
            ondelete="SET NULL",
            name="fk_agent_run_source_run_id",
        ),
        index=True,
    )

    # PRODUCTION / EVALUATION / REPLAY
    run_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="EVALUATION"
    )

    # PENDING / RUNNING / SUCCESS / FAILED / TIMEOUT / CANCELLED
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING"
    )

    agent_version: Mapped[str | None] = mapped_column(String(64))

    prompt_version: Mapped[str | None] = mapped_column(String(64))

    model_version: Mapped[str | None] = mapped_column(String(128))

    rule_version: Mapped[str | None] = mapped_column(String(64))

    product_snapshot_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_product_snapshot.id",
            ondelete="SET NULL",
            name="fk_agent_run_product_snapshot_id",
        ),
        index=True,
    )

    # Langfuse Trace ID，详细节点/模型/工具调用由 Langfuse 管理
    trace_id: Mapped[str | None] = mapped_column(String(128), index=True)

    input_data: Mapped[dict | None] = mapped_column(JSONB)

    output_data: Mapped[dict | None] = mapped_column(JSONB)

    token_usage: Mapped[dict | None] = mapped_column(JSONB)

    duration_ms: Mapped[int | None] = mapped_column(BigInteger)

    error_message: Mapped[str | None] = mapped_column(Text)

    ledger_hash: Mapped[str | None] = mapped_column(String(64))
    prompt_hash: Mapped[str | None] = mapped_column(String(64))
    prompt_content: Mapped[str | None] = mapped_column(Text)
    rag_context: Mapped[dict | None] = mapped_column(JSONB)
    tool_responses: Mapped[dict | None] = mapped_column(JSONB)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalResult(Base):
    """单个评测器对某次运行的单项评测结果，不仅保存结论还保存证据。"""

    __tablename__ = "eval_result"

    __table_args__ = (
        # 同一指标在同一执行上只允许一条结果，防止 Evaluator 重跑污染聚合
        UniqueConstraint(
            "case_run_id",
            "agent_run_id",
            "metric_name",
            "evaluator_version",
            name="uq_eval_result_case_agent_metric",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            "case_run_id IS NOT NULL OR agent_run_id IS NOT NULL",
            name="ck_eval_result_has_owner",
        ),
        Index("ix_eval_result_metric_status", "metric_name", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # 在线评测只有 agent_run，没有 case_run
    case_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_case_run.id",
            ondelete="SET NULL",
            name="fk_eval_result_case_run_id",
        ),
        index=True,
    )

    agent_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "agent_run.id",
            ondelete="CASCADE",
            name="fk_eval_result_agent_run_id",
        ),
        index=True,
    )

    evaluator_name: Mapped[str] = mapped_column(String(64), nullable=False)

    # RULE / LLM / TRACE
    evaluator_type: Mapped[str] = mapped_column(String(32), nullable=False)

    metric_name: Mapped[str] = mapped_column(String(64), nullable=False)

    score: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))

    # PASS / FAIL / ERROR
    status: Mapped[str] = mapped_column(String(32), nullable=False)

    details: Mapped[dict | None] = mapped_column(JSONB)

    evaluator_version: Mapped[str | None] = mapped_column(String(64))

    duration_ms: Mapped[int | None] = mapped_column(BigInteger)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AgentEvent(Base):
    """Agent 运行事件账本：运行内的输入、输出、节点、工具调用与检索证据。"""

    __tablename__ = "agent_event"
    __table_args__ = (
        UniqueConstraint("agent_run_id", "sequence", name="uq_agent_event_run_sequence"),
        Index("ix_agent_event_run_type", "agent_run_id", "event_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_run_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "agent_run.id",
            ondelete="CASCADE",
            name="fk_agent_event_agent_run_id",
        ),
        nullable=False,
        index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    node_name: Mapped[str | None] = mapped_column(String(128))
    tool_name: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
