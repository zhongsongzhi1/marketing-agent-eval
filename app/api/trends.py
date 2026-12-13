from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.services import trend_service
from app.services.trend_service import TrendNotFoundError, TrendStateError


class TaskTrendSummary(BaseModel):
    task_id: int
    task_code: str
    task_name: str | None = None
    status: str
    gate_status: str | None = None
    agent_version: str | None = None
    prompt_version: str | None = None
    model_version: str | None = None
    rule_version: str | None = None
    total_cases: int
    passed_cases: int
    pass_rate: Decimal | None = None
    created_at: datetime | None = None


class MetricTrend(BaseModel):
    metric_name: str
    baseline_pass_rate: Decimal | None = None
    current_pass_rate: Decimal | None = None
    delta: Decimal | None = None
    baseline_total: int
    current_total: int


class CaseTrendItem(BaseModel):
    case_code: str
    failures: list[str]
    previous_failures: list[str]


class TrendReport(BaseModel):
    current: TaskTrendSummary
    baseline: TaskTrendSummary | None = None
    verdict: str
    metrics: list[MetricTrend]
    new_failures: list[CaseTrendItem]
    fixed: list[CaseTrendItem]
    still_failing: list[CaseTrendItem]
    only_in_current: list[str]
    only_in_baseline: list[str]
    message: str | None = None


router = APIRouter(prefix="/trends", tags=["Trends"])


@router.get("/compare", response_model=TrendReport)
async def compare_tasks(
    current_task_id: int,
    baseline_task_id: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    """对比两个任务；不传基线时自动取同一数据集版本下最近一次已结束任务。"""

    try:
        return await trend_service.compare_tasks(db, current_task_id, baseline_task_id)
    except TrendNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except TrendStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
