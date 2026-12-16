from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EvalCase(Base):
    """测试用例主体，只保存身份信息，具体内容放在 eval_case_version。"""

    __tablename__ = "eval_case"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    case_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    case_name: Mapped[str] = mapped_column(String(128), nullable=False)

    # INPUT_UNDERSTANDING / PRODUCT_ACCURACY / AGENT_EXECUTION
    # CONTENT_QUALITY / MARKETING_COMPLIANCE / EXCEPTION_HANDLING
    category: Mapped[str] = mapped_column(String(64), nullable=False)

    # ACTIVE / DEPRECATED
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="ACTIVE"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class EvalCaseVersion(Base):
    """某个测试用例在某一版本下的完整内容，历史评测通过它保持可追溯。"""

    __tablename__ = "eval_case_version"

    __table_args__ = (
        UniqueConstraint("case_id", "version", name="uq_eval_case_version_case_version"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    case_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    version: Mapped[int] = mapped_column(Integer, nullable=False)

    input_data: Mapped[dict] = mapped_column(JSONB, nullable=False)

    business_context: Mapped[dict | None] = mapped_column(JSONB)

    expected_behavior: Mapped[dict | None] = mapped_column(JSONB)

    expected_params: Mapped[dict | None] = mapped_column(JSONB)

    expected_facts: Mapped[dict | None] = mapped_column(JSONB)

    evaluation_specs: Mapped[dict | None] = mapped_column(JSONB)

    # 用例版本默认使用的产品快照；快照被删除时置空，不影响用例版本本身
    product_snapshot_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "eval_product_snapshot.id",
            ondelete="SET NULL",
            name="fk_eval_case_version_product_snapshot_id",
        ),
        index=True,
    )

    # MANUAL / IMPORTED / GENERATED
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="MANUAL"
    )

    # PENDING / APPROVED / REJECTED
    approval_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="APPROVED"
    )

    # 审核操作留痕；历史数据与自动通过的版本保持为空
    approved_by: Mapped[str | None] = mapped_column(String(64))

    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalDatasetVersionCase(Base):
    """数据集版本与用例版本的绑定关系，保证已发布版本引用固定的用例内容。"""

    __tablename__ = "eval_dataset_version_case"

    __table_args__ = (
        UniqueConstraint(
            "dataset_version_id",
            "case_version_id",
            name="uq_eval_dataset_version_case_version_case",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    dataset_version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_dataset_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    case_version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_case_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    sequence: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalCaseTag(Base):
    """用例标签，golden/regression 等长期属性挂在用例主体上，供变更影响分析匹配。"""

    __tablename__ = "eval_case_tag"

    __table_args__ = (
        UniqueConstraint("case_id", "tag", name="uq_eval_case_tag_case_tag"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    case_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    tag: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

