"""线上流量评测：接收线上运行、抽样评测、汇总线上质量基线。

与离线评测的差别：线上运行没有测试用例，因此也没有 expected_facts/expected_params，
只能跑不依赖预期答案的指标（合规规则、渠道长度、LLM 质量评分）。
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.evaluation.evaluators import evaluate_specs
from app.models import AgentRun, EvalIssue, EvalProductSnapshot, EvalResult
from app.services import issue_service, transcript_service
from app.services.execution_service import COPY_TEXT_KEYS

RUN_MODE_PRODUCTION = "PRODUCTION"
ONLINE_SOURCE_TYPE = "ONLINE_RUN"
DEFAULT_EVALUATOR_VERSION = "ONLINE-E1"
TERMINAL_STATUSES = ("SUCCESS", "FAILED", "TIMEOUT")

# 线上维度切片：input_data 里的业务字段，或 agent_run 自身的版本列
DIMENSION_FIELDS: dict[str, tuple[str, str]] = {
    "product_code": ("input", "product_code"),
    "channel": ("input", "channel"),
    "target_persona": ("input", "target_persona"),
    "scenario": ("input", "scenario"),
    "agent_version": ("column", "agent_version"),
    "model_version": ("column", "model_version"),
}

# 线上运行没有预期答案，因此默认只启用不依赖 expected_facts 的指标
DEFAULT_ONLINE_SPECS: dict[str, dict] = {
    "marketing_compliance": {"enabled": True, "evaluator": "rule"},
    "sms_length": {"enabled": True, "evaluator": "rule"},
    "content_quality": {"enabled": True, "evaluator": "llm"},
}

# 抽样策略：recent 按 id 顺序取前 limit 条；stratified 按维度分组后组间轮转
SAMPLE_STRATEGIES = ("recent", "stratified")
# 分层抽样最多扫描的待评测运行数，避免一次拉全表
SAMPLE_SCAN_LIMIT = 1000


class OnlineEvalError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class AgentRunNotFoundError(OnlineEvalError):
    pass


class RunNotEvaluableError(OnlineEvalError):
    pass


def rule_only_specs() -> dict[str, dict]:
    """只保留纯规则指标，用于不调用 LLM 的廉价巡检。"""

    return {
        name: dict(spec)
        for name, spec in DEFAULT_ONLINE_SPECS.items()
        if spec.get("evaluator") == "rule"
    }


def _copy_text(output_data: dict | None) -> str:
    if not output_data:
        return ""
    for key in COPY_TEXT_KEYS:
        value = output_data.get(key)
        if isinstance(value, str):
            return value
    return "\n".join(str(value) for value in output_data.values())


def _rate(passed: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(passed / total, 4)


def _evaluator_type(details: dict) -> str:
    if "llm" in details or details.get("evaluator") == "llm":
        return "LLM"
    return "RULE"


def _dimension_expression(dimension: str):
    """把维度名映射成可用于 group by 的列表达式。"""

    if dimension not in DIMENSION_FIELDS:
        raise OnlineEvalError(
            f"unsupported dimension {dimension}, expected one of {sorted(DIMENSION_FIELDS)}"
        )
    kind, field = DIMENSION_FIELDS[dimension]
    if kind == "input":
        return AgentRun.input_data[field].astext
    return getattr(AgentRun, field)


async def ingest_agent_run(
    session: AsyncSession,
    *,
    run_code: str | None = None,
    status: str = "SUCCESS",
    input_data: dict | None = None,
    output_data: dict | None = None,
    trace_id: str | None = None,
    token_usage: dict | None = None,
    duration_ms: int | None = None,
    agent_version: str | None = None,
    prompt_version: str | None = None,
    model_version: str | None = None,
    rule_version: str | None = None,
    error_message: str | None = None,
    events: list[dict] | None = None,
) -> tuple[AgentRun, bool]:
    """线上系统回传一次运行记录，run_code 重复时不重复入库。"""

    if status not in TERMINAL_STATUSES:
        raise OnlineEvalError(
            f"status {status} is not terminal, expected one of {TERMINAL_STATUSES}"
        )

    if run_code:
        existing = await session.scalar(
            select(AgentRun).where(AgentRun.run_code == run_code)
        )
        if existing is not None:
            if existing.run_mode != RUN_MODE_PRODUCTION:
                raise OnlineEvalError(
                    f"agent run {run_code} exists but is {existing.run_mode}"
                )
            return existing, False

    completed_at = datetime.now(timezone.utc)
    started_at = None
    if duration_ms is not None:
        started_at = completed_at - timedelta(milliseconds=duration_ms)

    agent_run = AgentRun(
        run_code=run_code or f"ONLINE-{completed_at:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}",
        run_mode=RUN_MODE_PRODUCTION,
        status=status,
        agent_version=agent_version,
        prompt_version=prompt_version,
        model_version=model_version,
        rule_version=rule_version,
        trace_id=trace_id,
        input_data=input_data,
        output_data=output_data,
        token_usage=token_usage,
        duration_ms=duration_ms,
        error_message=error_message,
        started_at=started_at,
        completed_at=completed_at,
    )
    session.add(agent_run)
    await session.flush()
    if events:
        for item in events:
            await transcript_service.append_event(
                session,
                agent_run.id,
                item.get("event_type", "NODE"),
                item.get("payload") or {},
                node_name=item.get("node_name"),
                tool_name=item.get("tool_name"),
            )
    else:
        if input_data is not None:
            await transcript_service.append_event(
                session, agent_run.id, "INPUT", {"input_data": input_data}
            )
        if output_data is not None:
            await transcript_service.append_event(
                session, agent_run.id, "OUTPUT", {"output_data": output_data}
            )
        if error_message:
            await transcript_service.append_event(
                session, agent_run.id, "ERROR", {"error": error_message}
            )
    await transcript_service.finalize_ledger(session, agent_run.id)
    return agent_run, True


async def evaluate_agent_run(
    session: AsyncSession,
    agent_run_id: int,
    *,
    specs: dict[str, dict] | None = None,
    evaluator_version: str = DEFAULT_EVALUATOR_VERSION,
    retry_errors: bool = False,
) -> list[EvalResult]:
    """对一条线上运行跑评测；同一指标已评测过则跳过，保证可重复调用。"""

    agent_run = await session.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    if agent_run.run_mode != RUN_MODE_PRODUCTION:
        raise RunNotEvaluableError(
            f"agent run {agent_run_id} is {agent_run.run_mode}, only PRODUCTION is evaluable online"
        )
    if agent_run.status != "SUCCESS":
        raise RunNotEvaluableError(
            f"agent run {agent_run_id} is {agent_run.status}, only SUCCESS is evaluable"
        )

    resolved_specs = specs or DEFAULT_ONLINE_SPECS
    existing = (
        await session.execute(
            select(EvalResult.metric_name, EvalResult.status).where(
                EvalResult.agent_run_id == agent_run_id
            )
        )
    ).all()
    finished_metrics = {
        metric_name
        for metric_name, status in existing
        if not (retry_errors and status == "ERROR")
    }
    pending_specs = {
        name: spec for name, spec in resolved_specs.items() if name not in finished_metrics
    }
    if retry_errors:
        await session.execute(
            delete(EvalResult).where(
                EvalResult.agent_run_id == agent_run_id, EvalResult.status == "ERROR"
            )
        )
    if not pending_specs:
        return []

    product_data: dict = {}
    if agent_run.product_snapshot_id is not None:
        snapshot = await session.get(EvalProductSnapshot, agent_run.product_snapshot_id)
        if snapshot is not None:
            product_data = snapshot.product_data

    context = {
        "copy_text": _copy_text(agent_run.output_data),
        "expected_facts": {},
        "expected_params": {},
        "channel": (agent_run.input_data or {}).get("channel"),
        "product_data": product_data,
    }
    outcomes = await evaluate_specs(pending_specs, context)

    results: list[EvalResult] = []
    for outcome in outcomes:
        evaluator_type = _evaluator_type(outcome.details)
        result = EvalResult(
            case_run_id=None,
            agent_run_id=agent_run_id,
            evaluator_name=f"{outcome.metric_name}_{evaluator_type.lower()}_evaluator",
            evaluator_type=evaluator_type,
            metric_name=outcome.metric_name,
            score=outcome.score,
            status=outcome.status,
            details=outcome.details,
            evaluator_version=evaluator_version,
        )
        session.add(result)
        results.append(result)
    await session.flush()
    return results


def _pending_conditions(since: datetime | None) -> list:
    evaluated = (
        select(EvalResult.agent_run_id)
        .where(EvalResult.agent_run_id.is_not(None))
        .scalar_subquery()
    )
    conditions = [
        AgentRun.run_mode == RUN_MODE_PRODUCTION,
        AgentRun.status == "SUCCESS",
        AgentRun.id.not_in(evaluated),
    ]
    if since is not None:
        conditions.append(AgentRun.created_at >= since)
    return conditions


async def list_pending_runs(
    session: AsyncSession, *, limit: int = 20, since: datetime | None = None
) -> list[AgentRun]:
    """线上运行中尚未产生任何评测结果的部分，按时间顺序抽样。"""

    result = await session.execute(
        select(AgentRun).where(*_pending_conditions(since)).order_by(AgentRun.id).limit(limit)
    )
    return list(result.scalars().all())


async def sample_pending_runs(
    session: AsyncSession,
    *,
    limit: int = 20,
    since: datetime | None = None,
    strategy: str = "recent",
    dimensions: tuple[str, ...] = ("product_code", "channel"),
    per_group: int = 5,
) -> list[AgentRun]:
    """recent 按 id 顺序取前 limit 条；stratified 按维度分组后组间轮转，让每个产品/渠道都有样本。"""

    if limit < 1 or per_group < 1:
        raise OnlineEvalError(
            f"limit and per_group must be >= 1, got limit={limit} per_group={per_group}"
        )
    if strategy not in SAMPLE_STRATEGIES:
        raise OnlineEvalError(
            f"unsupported strategy {strategy}, expected one of {SAMPLE_STRATEGIES}"
        )
    if strategy == "recent":
        return await list_pending_runs(session, limit=limit, since=since)
    resolved = tuple(dict.fromkeys(dimensions))
    if not resolved:
        raise OnlineEvalError("dimensions must not be empty when strategy=stratified")
    expressions = [
        _dimension_expression(item).label(f"dim_{index}")
        for index, item in enumerate(resolved)
    ]
    rows = (
        await session.execute(
            select(AgentRun, *expressions)
            .where(*_pending_conditions(since))
            .order_by(AgentRun.id)
            .limit(SAMPLE_SCAN_LIMIT)
        )
    ).all()
    buckets: dict[tuple, list[AgentRun]] = {}
    for row in rows:
        key = tuple("-" if value in (None, "") else str(value) for value in row[1:])
        bucket = buckets.setdefault(key, [])
        if len(bucket) < per_group:
            bucket.append(row[0])
    selected: list[AgentRun] = []
    while len(selected) < limit:
        progressed = False
        for key in buckets:
            if buckets[key] and len(selected) < limit:
                selected.append(buckets[key].pop(0))
                progressed = True
        if not progressed:
            break
    return selected


async def evaluate_pending_runs(
    session: AsyncSession,
    *,
    limit: int = 20,
    since: datetime | None = None,
    specs: dict[str, dict] | None = None,
    evaluator_version: str = DEFAULT_EVALUATOR_VERSION,
    retry_errors: bool = False,
    strategy: str = "recent",
    per_group: int = 5,
) -> list[dict]:
    """抽样评测线上运行，逐条提交，长任务中断后可继续。"""

    runs = await sample_pending_runs(
        session, limit=limit, since=since, strategy=strategy, per_group=per_group
    )
    summaries: list[dict] = []
    for agent_run in runs:
        try:
            results = await evaluate_agent_run(
                session,
                agent_run.id,
                specs=specs,
                evaluator_version=evaluator_version,
                retry_errors=retry_errors,
            )
        except OnlineEvalError as exc:
            summaries.append(
                {
                    "agent_run_id": agent_run.id,
                    "run_code": agent_run.run_code,
                    "status": "SKIPPED",
                    "reason": str(exc),
                    "results": [],
                }
            )
            continue

        await session.commit()
        summaries.append(
            {
                "agent_run_id": agent_run.id,
                "run_code": agent_run.run_code,
                "status": "EVALUATED",
                "reason": None,
                "results": [
                    {
                        "metric_name": result.metric_name,
                        "status": result.status,
                        "score": result.score,
                    }
                    for result in results
                ],
            }
        )
    return summaries


async def summarize_online(
    session: AsyncSession,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    dimension: str | None = None,
) -> dict:
    """按指标汇总线上评测结果；可按业务维度切片观察问题集中在哪里。"""

    conditions = [
        EvalResult.agent_run_id.is_not(None),
        AgentRun.run_mode == RUN_MODE_PRODUCTION,
    ]
    if since is not None:
        conditions.append(AgentRun.created_at >= since)
    if until is not None:
        conditions.append(AgentRun.created_at < until)

    dimensions: list[dict] = []
    if dimension is not None:
        expression = _dimension_expression(dimension)
        dimension_rows = (
            await session.execute(
                select(expression.label("dim_value"), EvalResult.status, func.count())
                .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
                .where(*conditions)
                .group_by("dim_value", EvalResult.status)
            )
        ).all()

        buckets: dict[str, dict] = {}
        for value, status, count in dimension_rows:
            key = {"PASS": "passed", "FAIL": "failed", "ERROR": "error"}.get(status)
            if key is None:
                continue
            bucket = buckets.setdefault(
                value or "-",
                {"value": value or "-", "passed": 0, "failed": 0, "error": 0, "total": 0},
            )
            bucket[key] += count
            bucket["total"] += count
        for bucket in buckets.values():
            bucket["pass_rate"] = _rate(bucket["passed"], bucket["total"])
        dimensions = sorted(buckets.values(), key=lambda item: -item["total"])

    rows = (
        await session.execute(
            select(EvalResult.metric_name, EvalResult.status, func.count())
            .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
            .where(*conditions)
            .group_by(EvalResult.metric_name, EvalResult.status)
        )
    ).all()

    metrics: dict[str, dict] = {}
    totals = {"PASS": 0, "FAIL": 0, "ERROR": 0}
    for metric_name, status, count in rows:
        key = {"PASS": "passed", "FAIL": "failed", "ERROR": "error"}.get(status)
        if key is None:
            continue
        bucket = metrics.setdefault(
            metric_name,
            {"metric_name": metric_name, "passed": 0, "failed": 0, "error": 0, "total": 0},
        )
        bucket[key] += count
        bucket["total"] += count
        totals[status] += count

    for bucket in metrics.values():
        bucket["pass_rate"] = _rate(bucket["passed"], bucket["total"])

    runs_evaluated = await session.scalar(
        select(func.count(distinct(EvalResult.agent_run_id)))
        .select_from(EvalResult)
        .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
        .where(*conditions)
    )
    runs_failed = await session.scalar(
        select(func.count(distinct(EvalResult.agent_run_id)))
        .select_from(EvalResult)
        .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
        .where(*conditions, EvalResult.status == "FAIL")
    )

    total_results = totals["PASS"] + totals["FAIL"] + totals["ERROR"]
    return {
        "since": since.isoformat() if since is not None else None,
        "until": until.isoformat() if until is not None else None,
        "runs_evaluated": int(runs_evaluated or 0),
        "runs_failed": int(runs_failed or 0),
        "results_total": total_results,
        "passed": totals["PASS"],
        "failed": totals["FAIL"],
        "error": totals["ERROR"],
        "pass_rate": _rate(totals["PASS"], total_results),
        "metrics": sorted(metrics.values(), key=lambda item: item["metric_name"]),
        "dimension": dimension,
        "dimensions": dimensions,
    }


async def promote_online_failures(
    session: AsyncSession,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[list[EvalIssue], int]:
    """把线上 FAIL 结果沉淀成问题，已沉淀的跳过。"""

    conditions = [
        EvalResult.status == "FAIL",
        EvalResult.agent_run_id.is_not(None),
        AgentRun.run_mode == RUN_MODE_PRODUCTION,
    ]
    if since is not None:
        conditions.append(AgentRun.created_at >= since)
    if until is not None:
        conditions.append(AgentRun.created_at < until)

    result_ids = (
        await session.execute(
            select(EvalResult.id)
            .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
            .outerjoin(EvalIssue, EvalIssue.source_eval_result_id == EvalResult.id)
            .where(*conditions, EvalIssue.id.is_(None))
            .order_by(EvalResult.id)
        )
    ).scalars().all()

    skipped = await session.scalar(
        select(func.count())
        .select_from(EvalIssue)
        .join(EvalResult, EvalResult.id == EvalIssue.source_eval_result_id)
        .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
        .where(*conditions)
    )

    issues: list[EvalIssue] = []
    for result_id in result_ids:
        issue, _ = await issue_service.create_issue_from_result(
            session, result_id, source_type=ONLINE_SOURCE_TYPE
        )
        issues.append(issue)
    return issues, int(skipped or 0)


async def list_production_runs(
    session: AsyncSession,
    *,
    status: str | None = None,
    since: datetime | None = None,
    limit: int = 20,
) -> list[AgentRun]:
    statement = select(AgentRun).where(AgentRun.run_mode == RUN_MODE_PRODUCTION)
    if status is not None:
        statement = statement.where(AgentRun.status == status)
    if since is not None:
        statement = statement.where(AgentRun.created_at >= since)
    result = await session.execute(statement.order_by(AgentRun.id.desc()).limit(limit))
    return list(result.scalars().all())
