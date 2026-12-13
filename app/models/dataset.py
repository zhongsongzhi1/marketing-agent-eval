from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EvalDataset(Base):
    """数据集主体，只描述数据集本身，不保存具体测试用例。"""

    __tablename__ = "eval_dataset"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    dataset_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    dataset_name: Mapped[str] = mapped_column(String(128), nullable=False)

    description: Mapped[str | None] = mapped_column(Text)

    # GENERAL / GOLDEN / REGRESSION
    dataset_type: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="GENERAL"
    )

    # ACTIVE / INACTIVE
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="ACTIVE"
    )

    created_by: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class EvalDatasetVersion(Base):
    """数据集版本，记录某次评测实际使用的是哪一组用例版本。"""

    __tablename__ = "eval_dataset_version"

    __table_args__ = (
        UniqueConstraint(
            "dataset_id", "version", name="uq_eval_dataset_version_dataset_version"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    dataset_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("eval_dataset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    version: Mapped[str] = mapped_column(String(32), nullable=False)

    description: Mapped[str | None] = mapped_column(Text)

    # DRAFT / PUBLISHED / ARCHIVED
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="DRAFT"
    )

    case_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # 发布时冻结的用例组合指纹，用于校验历史版本内容是否被改动
    content_hash: Mapped[str | None] = mapped_column(String(128))

    created_by: Mapped[str | None] = mapped_column(String(64))

    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
