"""跨任务趋势对比：回答“这次改动变好还是变差”。"""

from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseRun,
    EvalCaseVersion,
    EvalResult,
    EvalTask,
    EvalTaskDataset,
)

VERDICT_REGRESSED = "REGRESSED"
VERDICT_IMPROVED = "IMPROVED"
VERDICT_UNCHANGED = "UNCHANGED"

CASE_PASSED = "PASSED"
CASE_FAILED = "FAILED"
CASE_NO_RESULT = "NO_RESULT"

# 历史回放复用源运行的 case_run，趋势对比必须排除，避免覆盖历史结论
RUN_MODE_REPLAY = "REPLAY"


class TrendNotFoundError(ValueError):
    """任务不存在。"""


class TrendStateError(ValueError):
    """任务不可比较（例如仍是 RUNNING 或没有可比基线）。"""


def _rate(part: int, total: int) -> Decimal | None:
    if not total:
        return None
    return (Decimal(part) / Decimal(total)).quantize(Decimal("0.0001"))


async def find_baseline_task_id(session: AsyncSession, task_id: int) -> int | None:
    """找同一数据集版本下、id 更小的最近一个已结束任务作为基线。"""

    dataset_ids = (
        await session.execute(
            select(EvalTaskDataset.dataset_version_id).where(
                EvalTaskDataset.task_id == task_id
            )
        )
    ).scalars().all()
    if not dataset_ids:
        return None

    return await session.scalar(
        select(EvalTask.id)
        .join(EvalTaskDataset, EvalTaskDataset.task_id == EvalTask.id)
        .where(
            EvalTaskDataset.dataset_version_id.in_(dataset_ids),
            EvalTask.id < task_id,
            EvalTask.status.in_(("SUCCESS", "FAILED")),
        )
        .order_by(EvalTask.id.desc())
        .limit(1)
    )


async def _collect(session: AsyncSession, task_id: int) -> dict:
    task = await session.get(EvalTask, task_id)
    if task is None:
        raise TrendNotFoundError(f"task {task_id} not found")
    if task.status == "RUNNING":
        raise TrendStateError(f"task {task_id} is still RUNNING, cannot compare yet")

    runs = (
        await session.execute(
            select(
                EvalCaseRun.id,
                EvalCaseRun.case_version_id,
                EvalCaseRun.run_status,
                EvalCase.case_code,
            )
            .join(EvalCaseVersion, EvalCaseVersion.id == EvalCaseRun.case_version_id)
            .join(EvalCase, EvalCase.id == EvalCaseVersion.case_id)
            .where(EvalCaseRun.task_id == task_id)
            .order_by(EvalCaseRun.id)
        )
    ).all()

    results = []
    if runs:
        results = (
            await session.execute(
                select(
                    EvalResult.case_run_id,
                    EvalResult.metric_name,
                    EvalResult.status,
                ).where(
                    EvalResult.case_run_id.in_([run.id for run in runs]),
                    # 离线结果可能没有 agent_run_id，NULL 必须保留
                    or_(
                        EvalResult.agent_run_id.is_(None),
                        EvalResult.agent_run_id.not_in(
                            select(AgentRun.id).where(
                                AgentRun.run_mode == RUN_MODE_REPLAY
                            )
                        ),
                    ),
                )
            )
        ).all()

    by_run: dict[int, dict[str, str]] = {}
    for row in results:
        by_run.setdefault(row.case_run_id, {})[row.metric_name] = row.status

    cases: dict[int, dict] = {}
    metric_totals: dict[str, dict[str, int]] = {}
    for run in runs:
        metrics = by_run.get(run.id, {})
        failures = {name for name, status in metrics.items() if status == "FAIL"}
        if run.run_status != "SUCCESS" or failures:
            outcome = CASE_FAILED
        elif not metrics:
            outcome = CASE_NO_RESULT
        else:
            outcome = CASE_PASSED

        for name, status in metrics.items():
            bucket = metric_totals.setdefault(name, {"passed": 0, "total": 0})
            bucket["total"] += 1
            if status == "PASS":
                bucket["passed"] += 1

        existing = cases.get(run.case_version_id)
        if existing is not None and existing["outcome"] == CASE_PASSED:
            continue
        cases[run.case_version_id] = {
            "case_code": run.case_code,
            "outcome": outcome,
            "failures": sorted(failures),
            "error_code": None if run.run_status == "SUCCESS" else run.run_status,
        }

    passed = sum(1 for item in cases.values() if item["outcome"] == CASE_PASSED)
    total = len(cases)
    return {
        "summary": {
            "task_id": task.id,
            "task_code": task.task_code,
            "task_name": task.task_name,
            "status": task.status,
            "gate_status": task.gate_status,
            "agent_version": task.agent_version,
            "prompt_version": task.prompt_version,
            "model_version": task.model_version,
            "rule_version": task.rule_version,
            "total_cases": total,
            "passed_cases": passed,
            "pass_rate": _rate(passed, total),
            "created_at": task.created_at,
        },
        "cases": cases,
        "metric_totals": metric_totals,
    }


async def compare_tasks(
    session: AsyncSession, current_task_id: int, baseline_task_id: int | None = None
) -> dict:
    current = await _collect(session, current_task_id)
    if baseline_task_id is None:
        baseline_task_id = await find_baseline_task_id(session, current_task_id)
    if baseline_task_id is None:
        return {
            "current": current["summary"],
            "baseline": None,
            "verdict": VERDICT_UNCHANGED,
            "metrics": [],
            "new_failures": [],
            "fixed": [],
            "still_failing": [],
            "only_in_current": sorted(
                item["case_code"] for item in current["cases"].values()
            ),
            "only_in_baseline": [],
            "message": "没有可比较的历史任务，本次作为基线",
        }

    baseline = await _collect(session, baseline_task_id)

    new_failures, fixed, still_failing = [], [], []
    for case_version_id, item in current["cases"].items():
        previous = baseline["cases"].get(case_version_id)
        if previous is None:
            continue
        entry = {
            "case_code": item["case_code"],
            "failures": item["failures"],
            "previous_failures": previous["failures"],
        }
        if item["outcome"] == CASE_FAILED and previous["outcome"] != CASE_FAILED:
            new_failures.append(entry)
        elif item["outcome"] == CASE_PASSED and previous["outcome"] == CASE_FAILED:
            fixed.append(entry)
        elif item["outcome"] == CASE_FAILED and previous["outcome"] == CASE_FAILED:
            still_failing.append(entry)

    only_in_current = [
        item["case_code"]
        for case_version_id, item in current["cases"].items()
        if case_version_id not in baseline["cases"]
    ]
    only_in_baseline = [
        item["case_code"]
        for case_version_id, item in baseline["cases"].items()
        if case_version_id not in current["cases"]
    ]

    metrics = []
    for name in sorted(set(current["metric_totals"]) | set(baseline["metric_totals"])):
        now = current["metric_totals"].get(name, {"passed": 0, "total": 0})
        before = baseline["metric_totals"].get(name, {"passed": 0, "total": 0})
        now_rate = _rate(now["passed"], now["total"])
        before_rate = _rate(before["passed"], before["total"])
        delta = None
        if now_rate is not None and before_rate is not None:
            delta = (now_rate - before_rate).quantize(Decimal("0.0001"))
        metrics.append(
            {
                "metric_name": name,
                "baseline_pass_rate": before_rate,
                "current_pass_rate": now_rate,
                "delta": delta,
                "baseline_total": before["total"],
                "current_total": now["total"],
            }
        )

    if new_failures:
        verdict = VERDICT_REGRESSED
    elif fixed:
        verdict = VERDICT_IMPROVED
    else:
        verdict = VERDICT_UNCHANGED

    return {
        "current": current["summary"],
        "baseline": baseline["summary"],
        "verdict": verdict,
        "metrics": metrics,
        "new_failures": new_failures,
        "fixed": fixed,
        "still_failing": still_failing,
        "only_in_current": only_in_current,
        "only_in_baseline": only_in_baseline,
        "message": None,
    }
