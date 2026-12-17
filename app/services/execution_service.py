"""单条用例执行：调用 AgentRunner -> 写 agent_run -> 跑规则评测器 -> 写 eval_result。"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner
from app.evaluation.evaluators import evaluate_specs
from app.models import (
    AgentRun,
    EvalCaseRun,
    EvalCaseVersion,
    EvalProductSnapshot,
    EvalResult,
    EvalTask,
)
from app.services import prompt_snapshot, transcript_service
from app.services.result_scope import exclude_replay_results

COPY_TEXT_KEYS = ("draft", "copy", "text", "sms", "content")

logger = logging.getLogger(__name__)


class ExecutionError(ValueError):
    pass


class ExecutionNotFoundError(ExecutionError):
    pass


class InvalidRunStateError(ExecutionError):
    pass


def _extract_copy_text(output_data: dict | None) -> str:
    if not output_data:
        return ""
    for key in COPY_TEXT_KEYS:
        value = output_data.get(key)
        if isinstance(value, str):
            return value
    return "\n".join(str(value) for value in output_data.values())


def _duration_ms(started_at: datetime, completed_at: datetime) -> int:
    return int((completed_at - started_at).total_seconds() * 1000)


async def execute_case_run(
    session: AsyncSession,
    *,
    task_id: int,
    case_run_id: int,
    runner: AgentRunner,
) -> tuple[EvalCaseRun, AgentRun | None, list[EvalResult]]:
    case_run = await session.get(EvalCaseRun, case_run_id)
    if case_run is None or case_run.task_id != task_id:
        raise ExecutionNotFoundError(f"case run {case_run_id} not found in task {task_id}")

    task = await session.get(EvalTask, task_id)
    if task is None:
        raise ExecutionNotFoundError(f"task {task_id} not found")
    if task.status != "RUNNING":
        raise InvalidRunStateError(f"task {task_id} is {task.status}, only RUNNING can execute")
    if case_run.run_status not in ("PENDING", "RUNNING"):
        raise InvalidRunStateError(
            f"case run {case_run_id} is {case_run.run_status}, already finished"
        )

    existing_results = await session.scalar(
        select(func.count())
        .select_from(EvalResult)
        .where(EvalResult.case_run_id == case_run_id, exclude_replay_results())
    )
    if existing_results:
        raise InvalidRunStateError(f"case run {case_run_id} already has evaluation results")

    case_version = await session.get(EvalCaseVersion, case_run.case_version_id)
    if case_version is None:
        raise ExecutionNotFoundError(f"case version {case_run.case_version_id} not found")

    snapshot_id = case_run.product_snapshot_id or case_version.product_snapshot_id
    product_data: dict = {}
    if snapshot_id is not None:
        snapshot = await session.get(EvalProductSnapshot, snapshot_id)
        if snapshot is not None:
            product_data = snapshot.product_data

    started_at = datetime.now(timezone.utc)
    case_run.run_status = "RUNNING"
    case_run.started_at = started_at

    agent_run = AgentRun(
        run_code=f"RUN-{task_id}-{case_run_id}-{uuid.uuid4().hex[:8]}",
        case_run_id=case_run_id,
        run_mode="EVALUATION",
        status="RUNNING",
        agent_version=task.agent_version,
        prompt_version=task.prompt_version,
        model_version=task.model_version,
        rule_version=task.rule_version,
        product_snapshot_id=snapshot_id,
        input_data=case_run.input_data,
        started_at=started_at,
    )
    agent_run.prompt_content, agent_run.prompt_hash = prompt_snapshot.extract_prompt(
        task.config_snapshot
    )
    session.add(agent_run)
    await session.flush()

    try:
        async with session.begin_nested():
            await transcript_service.append_event(
                session,
                agent_run.id,
                "INPUT",
                {
                    "input_data": case_run.input_data or {},
                    "product_data": product_data,
                    "config": task.config_snapshot or {},
                },
            )
    except Exception:  # noqa: BLE001  账本写入失败不能阻断评测执行（SAVEPOINT 已回滚，外层事务可用）
        logger.warning("append INPUT event failed for agent run %s", agent_run.id, exc_info=True)

    try:
        run_result = await runner.run(
            input_data=case_run.input_data or {},
            product_data=product_data,
            config=task.config_snapshot or {},
        )
    except Exception as exc:  # noqa: BLE001  Agent 异常必须落库，不能吞掉
        completed_at = datetime.now(timezone.utc)
        agent_run.status = "FAILED"
        agent_run.error_message = str(exc)
        agent_run.completed_at = completed_at
        agent_run.duration_ms = _duration_ms(started_at, completed_at)

        case_run.run_status = "FAILED"
        case_run.error_code = "AGENT_EXECUTION_ERROR"
        case_run.error_message = str(exc)
        case_run.completed_at = completed_at
        case_run.duration_ms = _duration_ms(started_at, completed_at)
        await session.flush()

        try:
            async with session.begin_nested():
                await transcript_service.append_event(
                    session, agent_run.id, "ERROR", {"error": str(exc)}
                )
                await transcript_service.finalize_ledger(session, agent_run.id)
        except Exception:  # noqa: BLE001  账本故障不覆盖原始异常与 FAILED 状态
            logger.warning(
                "append ERROR event failed for agent run %s", agent_run.id, exc_info=True
            )
        return case_run, agent_run, []

    completed_at = datetime.now(timezone.utc)
    agent_run.status = "SUCCESS"
    agent_run.output_data = run_result.output_data
    agent_run.trace_id = run_result.trace_id
    agent_run.token_usage = run_result.token_usage
    agent_run.completed_at = completed_at
    agent_run.duration_ms = _duration_ms(started_at, completed_at)

    try:
        async with session.begin_nested():
            await transcript_service.append_event(
                session,
                agent_run.id,
                "OUTPUT",
                {
                    "output_data": run_result.output_data,
                    "trace_id": run_result.trace_id,
                    "token_usage": run_result.token_usage,
                },
            )
            await transcript_service.finalize_ledger(session, agent_run.id)
    except Exception:  # noqa: BLE001  账本故障不改变评测成功结果
        logger.warning("append OUTPUT event failed for agent run %s", agent_run.id, exc_info=True)

    context = {
        "copy_text": _extract_copy_text(run_result.output_data),
        "expected_facts": case_version.expected_facts or {},
        "expected_params": case_version.expected_params or {},
        "channel": (case_run.input_data or {}).get("channel"),
        "product_data": product_data,
    }
    outcomes = await evaluate_specs(case_version.evaluation_specs or {}, context)

    results: list[EvalResult] = []
    for outcome in outcomes:
        result = EvalResult(
            case_run_id=case_run_id,
            agent_run_id=agent_run.id,
            evaluator_name=f"{outcome.metric_name}_rule_evaluator",
            evaluator_type="RULE",
            metric_name=outcome.metric_name,
            score=outcome.score,
            status=outcome.status,
            details=outcome.details,
            evaluator_version=task.evaluator_version,
        )
        session.add(result)
        results.append(result)

    case_run.run_status = "SUCCESS"
    case_run.output_data = run_result.output_data
    case_run.completed_at = completed_at
    case_run.duration_ms = _duration_ms(started_at, completed_at)
    await session.flush()
    return case_run, agent_run, results


async def list_case_run_results(
    session: AsyncSession, task_id: int, case_run_id: int
) -> list[EvalResult]:
    case_run = await session.get(EvalCaseRun, case_run_id)
    if case_run is None or case_run.task_id != task_id:
        raise ExecutionNotFoundError(f"case run {case_run_id} not found in task {task_id}")
    result = await session.execute(
        select(EvalResult)
        .where(EvalResult.case_run_id == case_run_id, exclude_replay_results())
        .order_by(EvalResult.id)
    )
    return list(result.scalars().all())


@dataclass
class CaseRunOutcome:
    case_run_id: int
    run_status: str
    error: str | None = None


async def count_pending_runs(
    session: AsyncSession, *, task_id: int
) -> tuple[int, int]:
    """校验任务可执行，返回 (可被队列领取的用例数, 已终态的用例数)。

    可领取 = PENDING，或租约已过期的 RUNNING（上一个 Worker 失联）。
    """

    task = await session.get(EvalTask, task_id)
    if task is None:
        raise ExecutionNotFoundError(f"task {task_id} not found")
    if task.status != "RUNNING":
        raise InvalidRunStateError(f"task {task_id} is {task.status}, only RUNNING can execute")

    claimable = await session.scalar(
        select(func.count())
        .select_from(EvalCaseRun)
        .where(
            EvalCaseRun.task_id == task_id,
            or_(
                EvalCaseRun.run_status == "PENDING",
                and_(
                    EvalCaseRun.run_status == "RUNNING",
                    EvalCaseRun.lease_expires_at < func.now(),
                ),
            ),
        )
    )
    total_runs = await session.scalar(
        select(func.count()).select_from(EvalCaseRun).where(EvalCaseRun.task_id == task_id)
    )
    claimable_count = int(claimable or 0)
    return claimable_count, int(total_runs or 0) - claimable_count



