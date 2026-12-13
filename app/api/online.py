"""线上流量评测接口：回传线上运行、抽样评测、线上质量基线、问题沉淀。"""

from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.reporting.online_html import render_online_report_html
from app.schemas.run import AgentRunRead, EvalResultRead
from app.services import guard_service, online_eval_service, report_service
from app.services.online_eval_service import (
    AgentRunNotFoundError,
    OnlineEvalError,
    RunNotEvaluableError,
)


class AgentRunIngestRequest(BaseModel):
    """线上系统回传的一次运行，run_code 用于幂等。"""

    run_code: str | None = Field(default=None, max_length=64)
    status: str = "SUCCESS"
    input_data: dict | None = None
    output_data: dict | None = None
    trace_id: str | None = None
    token_usage: dict | None = None
    duration_ms: int | None = None
    agent_version: str | None = None
    prompt_version: str | None = None
    model_version: str | None = None
    rule_version: str | None = None
    error_message: str | None = None


class AgentRunIngestRead(BaseModel):
    agent_run: AgentRunRead
    created: bool


class BatchEvaluateRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=200)
    since: datetime | None = None
    evaluator_version: str = online_eval_service.DEFAULT_EVALUATOR_VERSION
    include_llm: bool = True
    retry_errors: bool = False
    strategy: str = Field(default="recent", pattern="^(recent|stratified)$")
    per_group: int = Field(default=5, ge=1)


class RunResultItem(BaseModel):
    metric_name: str
    status: str
    score: Decimal | None = None


class RunEvaluationItem(BaseModel):
    agent_run_id: int
    run_code: str
    status: str
    reason: str | None = None
    results: list[RunResultItem] = Field(default_factory=list)


class AgentRunEvaluationRead(BaseModel):
    agent_run_id: int
    results: list[EvalResultRead]


class MetricSummary(BaseModel):
    metric_name: str
    passed: int
    failed: int
    error: int
    total: int
    pass_rate: float | None = None


class DimensionSummary(BaseModel):
    value: str
    passed: int
    failed: int
    error: int
    total: int
    pass_rate: float | None = None


class OnlineSummary(BaseModel):
    since: str | None = None
    until: str | None = None
    runs_evaluated: int
    runs_failed: int
    results_total: int
    passed: int
    failed: int
    error: int
    pass_rate: float | None = None
    metrics: list[MetricSummary]
    dimension: str | None = None
    dimensions: list[DimensionSummary] = Field(default_factory=list)


class PromoteIssuesRead(BaseModel):
    created: list[str]
    skipped: int


class GuardCheckRequest(BaseModel):
    text: str = Field(min_length=1, description="待检查文案")
    channel: str | None = None
    run_code: str | None = Field(default=None, max_length=64)
    persist: bool = False

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text 不能为空")
        return value


router = APIRouter(prefix="/online", tags=["Online"])


@router.post("/runs", response_model=AgentRunIngestRead, status_code=201)
async def ingest_agent_run(
    payload: AgentRunIngestRequest, db: AsyncSession = Depends(get_db)
):
    """线上 Agent 上报一次运行；同一 run_code 重复上报直接返回已有记录。"""

    try:
        agent_run, created = await online_eval_service.ingest_agent_run(
            db, **payload.model_dump()
        )
        await db.commit()
    except OnlineEvalError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    return AgentRunIngestRead(agent_run=agent_run, created=created)


@router.get("/runs", response_model=list[AgentRunRead])
async def list_online_runs(
    status: str | None = None,
    since: datetime | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    return await online_eval_service.list_production_runs(
        db, status=status, since=since, limit=limit
    )


@router.post("/runs/{agent_run_id}/evaluate", response_model=AgentRunEvaluationRead)
async def evaluate_online_run(
    agent_run_id: int,
    evaluator_version: str = online_eval_service.DEFAULT_EVALUATOR_VERSION,
    include_llm: bool = True,
    retry_errors: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """对单条线上运行跑评测；已评测过的指标自动跳过。"""

    specs = None if include_llm else online_eval_service.rule_only_specs()
    try:
        results = await online_eval_service.evaluate_agent_run(
            db,
            agent_run_id,
            specs=specs,
            evaluator_version=evaluator_version,
            retry_errors=retry_errors,
        )
        await db.commit()
    except AgentRunNotFoundError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except RunNotEvaluableError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except OnlineEvalError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    return AgentRunEvaluationRead(agent_run_id=agent_run_id, results=results)


@router.post("/evaluate", response_model=list[RunEvaluationItem])
async def evaluate_pending_runs(
    payload: BatchEvaluateRequest, db: AsyncSession = Depends(get_db)
):
    """抽样评测尚未评测的线上运行，逐条提交。"""

    specs = None if payload.include_llm else online_eval_service.rule_only_specs()
    summaries = await online_eval_service.evaluate_pending_runs(
        db,
        limit=payload.limit,
        since=payload.since,
        specs=specs,
        evaluator_version=payload.evaluator_version,
        retry_errors=payload.retry_errors,
        strategy=payload.strategy,
        per_group=payload.per_group,
    )
    return [RunEvaluationItem(**item) for item in summaries]


@router.get("/summary", response_model=OnlineSummary)
async def get_online_summary(
    since: datetime | None = None,
    until: datetime | None = None,
    dimension: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """线上质量基线：按指标统计通过率，可按业务维度切片。"""

    try:
        return await online_eval_service.summarize_online(
            db, since=since, until=until, dimension=dimension
        )
    except OnlineEvalError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/scheduler")
async def scheduler_status():
    """定时抽样与告警的运行状态，便于运维排查。"""

    from app.core.config import settings
    from app.core.online_scheduler import online_eval_scheduler

    return {
        "enabled": settings.ONLINE_EVAL_ENABLED,
        "running": online_eval_scheduler.running,
        "interval_seconds": online_eval_scheduler.interval_seconds,
        "batch_limit": online_eval_scheduler.batch_limit,
        "include_llm": online_eval_scheduler.include_llm,
        "sample_strategy": online_eval_scheduler.sample_strategy,
        "per_group": online_eval_scheduler.per_group,
        "alert_configured": bool(online_eval_scheduler.alert_url),
        "fail_rate_threshold": online_eval_scheduler.fail_rate_threshold,
        "last_run": online_eval_scheduler.last_run,
    }


@router.get("/report", response_class=HTMLResponse)
async def online_quality_report(
    since: datetime | None = None,
    until: datetime | None = None,
    run_limit: int = Query(default=50, ge=1, le=500),
    dimension: str | None = None,
    download: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """线上质量 HTML 报告：指标通过率、维度切片、按天走势与失败运行证据。"""

    try:
        report = await report_service.build_online_report(
            db, since=since, until=until, run_limit=run_limit, dimension=dimension
        )
    except OnlineEvalError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    headers = (
        {"Content-Disposition": 'attachment; filename="online-report.html"'}
        if download
        else None
    )
    return HTMLResponse(content=render_online_report_html(report), headers=headers)


@router.post("/promote-issues", response_model=PromoteIssuesRead)
async def promote_online_issues(
    since: datetime | None = None,
    until: datetime | None = None,
    db: AsyncSession = Depends(get_db),
):
    """把线上 FAIL 结果沉淀成问题，已沉淀的跳过。"""

    issues, skipped = await online_eval_service.promote_online_failures(
        db, since=since, until=until
    )
    await db.commit()
    return PromoteIssuesRead(
        created=[issue.issue_code for issue in issues], skipped=skipped
    )


@router.post("/guard")
async def guard_check(payload: GuardCheckRequest, db: AsyncSession = Depends(get_db)):
    """同步规则闸门：合规与渠道长度，默认只返回结论不落库。"""

    run_code = (
        (payload.run_code or guard_service.generate_run_code())
        if payload.persist
        else None
    )
    try:
        decision, agent_run, _results = await guard_service.check_and_record(
            db, payload.text, channel=payload.channel, run_code=run_code
        )
        await db.commit()
    except guard_service.GuardPersistError as exc:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(exc))
    return {
        **asdict(decision),
        "agent_run_id": agent_run.id if agent_run is not None else None,
    }


@router.get("/guard/config")
async def get_guard_config():
    """闸门当前配置：只暴露阈值与词表数量，不返回完整禁用词。"""

    return guard_service.guard_config()
