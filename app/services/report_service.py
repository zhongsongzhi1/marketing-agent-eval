"""评测报告数据装配：一次任务的结果、指标汇总与趋势结论。"""

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseRun,
    EvalCaseVersion,
    EvalDataset,
    EvalDatasetVersion,
    EvalResult,
    EvalTask,
)
from app.services import online_eval_service, trend_service

# 历史回放复用源运行的 case_run，聚合时必须排除，避免同一用例被统计两次
RUN_MODE_REPLAY = "REPLAY"


def _replay_run_ids():
    return select(AgentRun.id).where(AgentRun.run_mode == RUN_MODE_REPLAY)


def _exclude_replay_results():
    # 离线结果可能没有 agent_run_id，NULL 必须保留
    return or_(
        EvalResult.agent_run_id.is_(None),
        EvalResult.agent_run_id.not_in(_replay_run_ids()),
    )


class ReportNotFoundError(ValueError):
    """任务不存在。"""


def _rate(part: int, total: int) -> Decimal | None:
    if not total:
        return None
    return (Decimal(part) / Decimal(total)).quantize(Decimal("0.0001"))


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _extract_draft(output_data: dict | None) -> str:
    if not output_data:
        return ""
    for key in ("draft", "copy", "text", "sms", "content"):
        value = output_data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


async def build_task_report(
    session: AsyncSession, task_id: int, include_trend: bool = True
) -> dict:
    task = await session.get(EvalTask, task_id)
    if task is None:
        raise ReportNotFoundError(f"task {task_id} not found")

    from app.models import EvalTaskDataset

    datasets = (
        await session.execute(
            select(
                EvalDataset.dataset_code,
                EvalDataset.dataset_name,
                EvalDatasetVersion.version,
                EvalTaskDataset.case_count,
            )
            .join(
                EvalTaskDataset,
                EvalTaskDataset.dataset_version_id == EvalDatasetVersion.id,
            )
            .join(EvalDataset, EvalDataset.id == EvalDatasetVersion.dataset_id)
            .where(EvalTaskDataset.task_id == task_id)
            .order_by(EvalTaskDataset.id)
        )
    ).all()

    runs = (
        await session.execute(
            select(
                EvalCaseRun.id,
                EvalCaseRun.case_version_id,
                EvalCaseRun.attempt_no,
                EvalCaseRun.run_status,
                EvalCaseRun.duration_ms,
                EvalCaseRun.error_message,
                EvalCaseVersion.version.label("case_version"),
                EvalCase.case_code,
                EvalCase.case_name,
                EvalCase.category,
            )
            .join(EvalCaseVersion, EvalCaseVersion.id == EvalCaseRun.case_version_id)
            .join(EvalCase, EvalCase.id == EvalCaseVersion.case_id)
            .where(EvalCaseRun.task_id == task_id)
            .order_by(EvalCaseRun.id)
        )
    ).all()

    latest: dict[int, object] = {}
    for row in runs:
        latest[row.case_version_id] = row
    ordered_rows = list(latest.values())

    run_ids = [row.id for row in ordered_rows]
    results = []
    agent_runs: dict[int, AgentRun] = {}
    if run_ids:
        results = (
            await session.execute(
                select(EvalResult)
                .where(
                    EvalResult.case_run_id.in_(run_ids),
                    _exclude_replay_results(),
                )
                .order_by(EvalResult.metric_name)
            )
        ).scalars().all()
        for agent_run in (
            await session.execute(
                select(AgentRun)
                .where(
                    AgentRun.case_run_id.in_(run_ids),
                    AgentRun.run_mode != RUN_MODE_REPLAY,
                )
                .order_by(AgentRun.id)
            )
        ).scalars().all():
            agent_runs[agent_run.case_run_id] = agent_run

    by_run: dict[int, list[EvalResult]] = {}
    metric_totals: dict[str, dict[str, int]] = {}
    for result in results:
        by_run.setdefault(result.case_run_id, []).append(result)
        bucket = metric_totals.setdefault(
            result.metric_name, {"passed": 0, "failed": 0, "error": 0}
        )
        if result.status == "PASS":
            bucket["passed"] += 1
        elif result.status == "FAIL":
            bucket["failed"] += 1
        else:
            bucket["error"] += 1

    cases = []
    for row in ordered_rows:
        run_results = by_run.get(row.id, [])
        agent_run = agent_runs.get(row.id)
        failed_metrics = [item.metric_name for item in run_results if item.status == "FAIL"]
        if row.run_status != "SUCCESS" or failed_metrics:
            outcome = "FAILED"
        elif not run_results:
            outcome = "NO_RESULT"
        else:
            outcome = "PASSED"
        cases.append(
            {
                "case_code": row.case_code,
                "case_name": row.case_name,
                "category": row.category,
                "case_version": row.case_version,
                "attempt_no": row.attempt_no,
                "run_status": row.run_status,
                "outcome": outcome,
                "duration_ms": row.duration_ms,
                "error_message": row.error_message,
                "draft": _extract_draft(agent_run.output_data if agent_run else None),
                "trace_id": agent_run.trace_id if agent_run else None,
                "token_usage": _jsonable(agent_run.token_usage) if agent_run else None,
                "results": [
                    {
                        "metric_name": item.metric_name,
                        "status": item.status,
                        "score": None if item.score is None else str(item.score),
                        "evaluator_name": item.evaluator_name,
                        "evaluator_type": item.evaluator_type,
                        "evaluator_version": item.evaluator_version,
                        "details": _jsonable(item.details),
                    }
                    for item in run_results
                ],
            }
        )

    failed_cases = sum(1 for item in cases if item["outcome"] == "FAILED")
    passed_cases = sum(1 for item in cases if item["outcome"] == "PASSED")
    total_cases = len(cases)

    trend = None
    if include_trend:
        try:
            trend = await trend_service.compare_tasks(session, task_id)
        except (trend_service.TrendNotFoundError, trend_service.TrendStateError):
            trend = None
    if trend is not None:
        trend = _jsonable(trend)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "task": {
            "task_id": task.id,
            "task_code": task.task_code,
            "task_name": task.task_name,
            "evaluation_mode": task.evaluation_mode,
            "status": task.status,
            "gate_status": task.gate_status,
            "agent_version": task.agent_version,
            "workflow_commit": task.workflow_commit,
            "prompt_version": task.prompt_version,
            "model_version": task.model_version,
            "rule_version": task.rule_version,
            "evaluator_version": task.evaluator_version,
            "created_at": _jsonable(task.created_at),
            "started_at": _jsonable(task.started_at),
            "completed_at": _jsonable(task.completed_at),
            "config_snapshot": _jsonable(task.config_snapshot),
        },
        "datasets": [
            {
                "dataset_code": item.dataset_code,
                "dataset_name": item.dataset_name,
                "version": item.version,
                "case_count": item.case_count,
            }
            for item in datasets
        ],
        "summary": {
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "failed_cases": failed_cases,
            "agent_failed_cases": sum(
                1 for item in cases if item["run_status"] != "SUCCESS"
            ),
            "pass_rate": _jsonable(_rate(passed_cases, total_cases)),
        },
        "metrics": [
            {
                "metric_name": name,
                "passed": bucket["passed"],
                "failed": bucket["failed"],
                "error": bucket["error"],
                "total": bucket["passed"] + bucket["failed"] + bucket["error"],
                "pass_rate": _jsonable(
                    _rate(
                        bucket["passed"],
                        bucket["passed"] + bucket["failed"] + bucket["error"],
                    )
                ),
            }
            for name, bucket in sorted(metric_totals.items())
        ],
        "cases": cases,
        "trend": trend,
    }


def _extract_run_input(input_data: dict | None) -> dict:
    data = input_data or {}
    return {
        "product_code": data.get("product_code"),
        "target_persona": data.get("target_persona"),
        "scenario": data.get("scenario"),
        "channel": data.get("channel"),
    }


async def _daily_trend(
    session: AsyncSession, conditions: list
) -> list[dict]:
    """按天聚合线上评测通过率，用于观察质量走势。"""

    rows = (
        await session.execute(
            select(
                func.date_trunc("day", AgentRun.created_at).label("day"),
                EvalResult.status,
                func.count(),
            )
            .join(AgentRun, AgentRun.id == EvalResult.agent_run_id)
            .where(*conditions)
            .group_by("day", EvalResult.status)
            .order_by("day")
        )
    ).all()

    buckets: dict[object, dict[str, int]] = {}
    for day, status, count in rows:
        bucket = buckets.setdefault(day, {"passed": 0, "failed": 0, "error": 0})
        key = {"PASS": "passed", "FAIL": "failed", "ERROR": "error"}.get(status)
        if key is not None:
            bucket[key] += count

    trend: list[dict] = []
    for day in sorted(buckets):
        bucket = buckets[day]
        total = sum(bucket.values())
        trend.append(
            {
                "date": day.date().isoformat(),
                "passed": bucket["passed"],
                "failed": bucket["failed"],
                "error": bucket["error"],
                "total": total,
                "pass_rate": _jsonable(_rate(bucket["passed"], total)),
            }
        )
    return trend


async def build_online_report(
    session: AsyncSession,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    run_limit: int = 50,
    dimension: str | None = None,
) -> dict:
    """线上质量报告：时间窗内的指标通过率、维度切片、按天走势与失败运行证据。"""

    summary = await online_eval_service.summarize_online(
        session, since=since, until=until, dimension=dimension
    )

    conditions = [AgentRun.run_mode == online_eval_service.RUN_MODE_PRODUCTION]
    if since is not None:
        conditions.append(AgentRun.created_at >= since)
    if until is not None:
        conditions.append(AgentRun.created_at < until)

    evaluated_ids = (
        select(EvalResult.agent_run_id)
        .where(EvalResult.agent_run_id.is_not(None))
        .scalar_subquery()
    )
    runs = (
        await session.execute(
            select(AgentRun)
            .where(*conditions, AgentRun.id.in_(evaluated_ids))
            .order_by(AgentRun.id.desc())
            .limit(run_limit)
        )
    ).scalars().all()

    run_ids = [run.id for run in runs]
    results = []
    if run_ids:
        results = (
            await session.execute(
                select(EvalResult)
                .where(EvalResult.agent_run_id.in_(run_ids))
                .order_by(EvalResult.metric_name)
            )
        ).scalars().all()

    by_run: dict[int, list[EvalResult]] = {}
    for item in results:
        by_run.setdefault(item.agent_run_id, []).append(item)

    run_items: list[dict] = []
    for run in runs:
        run_results = by_run.get(run.id, [])
        failed_metrics = [item.metric_name for item in run_results if item.status == "FAIL"]
        errored_metrics = [
            item.metric_name for item in run_results if item.status == "ERROR"
        ]
        if failed_metrics:
            outcome = "FAILED"
        elif errored_metrics:
            outcome = "ERROR"
        else:
            outcome = "PASSED"
        run_items.append(
            {
                "agent_run_id": run.id,
                "run_code": run.run_code,
                "status": run.status,
                "outcome": outcome,
                "trace_id": run.trace_id,
                "duration_ms": run.duration_ms,
                "created_at": _jsonable(run.created_at),
                "agent_version": run.agent_version,
                "model_version": run.model_version,
                "input": _extract_run_input(run.input_data),
                "draft": _extract_draft(run.output_data),
                "failed_metrics": failed_metrics,
                "errored_metrics": errored_metrics,
                "results": [
                    {
                        "metric_name": item.metric_name,
                        "status": item.status,
                        "score": None if item.score is None else str(item.score),
                        "evaluator_name": item.evaluator_name,
                        "evaluator_type": item.evaluator_type,
                        "details": _jsonable(item.details),
                    }
                    for item in run_results
                ],
            }
        )

    trend_conditions = [
        EvalResult.agent_run_id.is_not(None),
        AgentRun.run_mode == online_eval_service.RUN_MODE_PRODUCTION,
    ]
    if since is not None:
        trend_conditions.append(AgentRun.created_at >= since)
    if until is not None:
        trend_conditions.append(AgentRun.created_at < until)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {
            "since": _jsonable(since),
            "until": _jsonable(until),
        },
        "summary": summary,
        "daily": await _daily_trend(session, trend_conditions),
        "runs": run_items,
        "run_limit": run_limit,
    }
