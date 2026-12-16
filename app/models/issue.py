from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EvalIssue(Base):
    """业务质量问题，来源可以是评测结果，也可以是线上运行。"""

    __tablename__ = "eval_issue"

    __table_args__ = (
        # 问题必须能追溯到至少一个来源，避免空壳问题记录
        CheckConstraint(
            "source_run_id IS NOT NULL"
            " OR source_case_run_id IS NOT NULL"
            " OR source_eval_result_id IS NOT NULL",
            name="ck_eval_issue_has_source",
        ),
        Index("ix_eval_issue_status_severity", "status", "severity"),
        # 一条评测结果最多产生一个问题
        UniqueConstraint(
            "source_eval_result_id", name="uq_eval_issue_source_eval_result_id"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    issue_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    title: Mapped[str] = mapped_column(String(256), nullable=False)

    # PRODUCT_INFORMATION_ERROR / MARKETING_COMPLIANCE / PERSONA_MISMATCH
    # SELLING_POINT_MISSING / CONTENT_QUALITY / CHANNEL_MISMATCH / AGENT_EXECUTION_ERROR
    business_issue_type: Mapped[str] = mapped_column(String(64), nullable=False)

    # LOW / MEDIUM / HIGH / CRITICAL
    severity: Mapped[str] = mapped_column(String(32), nullable=False)

    # PENDING / ANALYZING / ROOT_CAUSE_CONFIRMED / FIXING / FIXED
    # REGRESSION_TESTING / VERIFIED / CLOSED
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING"
    )

    description: Mapped[str | None] = mapped_column(Text)

    # OFFLINE_EVALUATION / ONLINE_RUN / MANUAL
    source_type: Mapped[str | None] = mapped_column(String(32))

    source_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("agent_run.id", ondelete="SET NULL", name="fk_eval_issue_source_run_id"),
        index=True,
    )

    source_case_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_case_run.id",
            ondelete="SET NULL",
            name="fk_eval_issue_source_case_run_id",
        ),
        index=True,
    )

    # 一条评测结果最多产生一个问题
    source_eval_result_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_result.id",
            ondelete="SET NULL",
            name="fk_eval_issue_source_eval_result_id",
        ),
    )

    # 与 eval_issue_analysis.confirmed_cause 同步，便于直接按根因筛选
    confirmed_root_cause: Mapped[str | None] = mapped_column(String(64))

    assignee: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvalIssueEvidence(Base):
    """问题证据，一个问题可以收集多条来自不同环节的证据。"""

    __tablename__ = "eval_issue_evidence"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    issue_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_issue.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # 预留关联 Agent Event，第一版还没有 Transcript Ledger 时为空
    event_id: Mapped[int | None] = mapped_column(BigInteger)

    # 未接入 Agent Event 时先用 trace_id 定位证据来源
    trace_id: Mapped[str | None] = mapped_column(String(128), index=True)

    # INPUT_DATA / PRODUCT_DATA / RETRIEVAL_RESULT / TOOL_RESULT
    # MODEL_OUTPUT / AUDIT_RESULT / TRACE_EVENT / EVALUATION_RESULT
    evidence_type: Mapped[str] = mapped_column(String(64), nullable=False)

    evidence_source: Mapped[str | None] = mapped_column(String(64))

    expected_value: Mapped[dict | None] = mapped_column(JSONB)

    actual_value: Mapped[dict | None] = mapped_column(JSONB)

    evidence_content: Mapped[dict | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalIssueAnalysis(Base):
    """一次根因分析记录，多次分析各自留痕，最终结论回写 eval_issue。"""

    __tablename__ = "eval_issue_analysis"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    issue_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_issue.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # RULE / LLM / HYBRID / MANUAL
    analysis_method: Mapped[str] = mapped_column(String(32), nullable=False)

    # {"candidates": [{"cause": ..., "confidence": ..., "reason": ...}]}
    candidate_causes: Mapped[dict | None] = mapped_column(JSONB)

    # 模型辅助置信度，非统计校准概率
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))

    # DATA_ERROR / RETRIEVAL_ERROR / AGENT_EXECUTION_ERROR / PROMPT_ERROR
    # MODEL_GENERATION_ERROR / COMPLIANCE_RULE_ERROR / EVALUATOR_ERROR / TEST_CASE_ERROR
    confirmed_cause: Mapped[str | None] = mapped_column(String(64))

    analysis_summary: Mapped[str | None] = mapped_column(Text)

    reviewer: Mapped[str | None] = mapped_column(String(64))

    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalIssueCase(Base):
    """问题与测试用例的关联，把问题沉淀成可重复执行的回归用例。"""

    __tablename__ = "eval_issue_case"

    __table_args__ = (
        UniqueConstraint(
            "issue_id", "case_id", "relation_type", name="uq_eval_issue_case_issue_case_type"
        ),
        # 一个问题最多沉淀一条回归用例关联，避免并发重复生成
        Index(
            "uq_eval_issue_case_regression_issue",
            "issue_id",
            unique=True,
            postgresql_where=text("relation_type = 'REGRESSION_CASE'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    issue_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_issue.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    case_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_case.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    case_version_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("eval_case_version.id", ondelete="SET NULL"),
        index=True,
    )

    # ROOT_CASE / REGRESSION_CASE / RELATED_CASE
    relation_type: Mapped[str] = mapped_column(String(32), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
