from datetime import datetime

from sqlalchemy import BigInteger, DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EvalProductSnapshot(Base):
    """贷款产品数据快照，保证历史评测可复现，不受产品数据变更影响。"""

    __tablename__ = "eval_product_snapshot"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    snapshot_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    product_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    product_version: Mapped[str | None] = mapped_column(String(64))

    product_data: Mapped[dict] = mapped_column(JSONB, nullable=False)

    # 产品数据内容哈希，用于判断快照内容是否变化
    data_hash: Mapped[str] = mapped_column(String(128), nullable=False)

    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
