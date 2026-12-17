"""评测任务服务：创建任务时按数据集版本生成 Case Run，状态与计数按事务边界收敛。"""

from datetime import datetime, timezone

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    EvalCaseRun,
    EvalCaseVersion,
    EvalDatasetVersion,
    EvalDatasetVersionCase,
    EvalTask,
    EvalTaskDataset,
)
from app.services import prompt_snapshot
from app.services.query_utils import like_pattern
from app.services.result_scope import NON_REPLAY_RESULT_SQL

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"

GATE_PASSED = "PASSED"
GATE_BLOCKED = "BLOCKED"


def _normalize_gate_config(config: dict | None) -> dict:
    """校验并补全门禁配置，非法配置直接拒绝，避免脏配置静默放行。"""
    if config is None:
        return {"min_pass_rate": None, "max_failed_cases": 0, "block_on": ["FAIL"]}
    rate = config.get("min_pass_rate")
    if rate is not None and (isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1):
        raise InvalidTaskStateError(f"gate.min_pass_rate must be within [0,1], got {rate!r}")
    max_failed = config.get("max_failed_cases", 0)
    if isinstance(max_failed, bool) or not isinstance(max_failed, int) or max_failed < 0:
        raise InvalidTaskStateError(f"gate.max_failed_cases must be a non-negative int, got {max_failed!r}")
    block_on = config.get("block_on", ["FAIL"])
    if not isinstance(block_on, (list, tuple)) or not block_on or any(item not in ("FAIL", "ERROR") for item in block_on):
        raise InvalidTaskStateError(f"gate.block_on must be a non-empty subset of ['FAIL', 'ERROR'], got {block_on!r}")
    return {"min_pass_rate": float(rate) if rate is not None else None, "max_failed_cases": max_failed, "block_on": list(block_on)}


def evaluate_gate(passed_cases: int, failed_cases: int, total_cases: int, config: dict | None = None) -> str | None:
    """按门禁配置判定结论；config 为 None 时保持"任一失败即 BLOCKED"的旧语义。"""
    if total_cases <= 0:
        return None
    if config is None:
        return None if passed_cases == 0 and failed_cases == 0 else (GATE_BLOCKED if failed_cases > 0 else GATE_PASSED)
    gate = _normalize_gate_config(config)
    inconclusive = max(0, total_cases - passed_cases - failed_cases)
    if "FAIL" in gate["block_on"] and failed_cases > gate["max_failed_cases"]:
        return GATE_BLOCKED
    if "ERROR" in gate["block_on"] and inconclusive > 0:
        return GATE_BLOCKED
    if gate["min_pass_rate"] is not None and passed_cases / total_cases < gate["min_pass_rate"]:
        return GATE_BLOCKED
    return GATE_PASSED


class TaskServiceError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class TaskNotFoundError(TaskServiceError):
    pass


class DatasetVersionNotPublishedError(TaskServiceError):
    pass


class InvalidTaskStateError(TaskServiceError):
    pass


class InvalidConfigSnapshotError(TaskServiceError):
    """任务配置快照格式非法（提示词内容/哈希不一致等）。"""


async def create_task(
    session: AsyncSession,
    *,
    task_code: str,
    task_name: str,
    evaluation_mode: str,
    dataset_version_ids: list[int],
    config_snapshot: dict,
    agent_version: str | None = None,
    workflow_commit: str | None = None,
    prompt_version: str | None = None,
    model_version: str | None = None,
    rule_version: str | None = None,
    evaluator_version: str | None = None,
    created_by: str | None = None,
) -> EvalTask:
    """在同一个事务里创建任务、任务-数据集关联与全部 Case Run。"""

    versions: list[EvalDatasetVersion] = []
    for version_id in dataset_version_ids:
        version = await session.get(EvalDatasetVersion, version_id)
        if version is None:
            raise TaskNotFoundError(f"dataset version {version_id} not found")
        if version.status != "PUBLISHED":
            raise DatasetVersionNotPublishedError(
                f"dataset version {version_id} is {version.status}, only PUBLISHED is evaluable"
            )
        versions.append(version)

    _normalize_gate_config((config_snapshot or {}).get("gate"))
    try:
        prompt_snapshot.validate_prompt_snapshot(config_snapshot)
    except prompt_snapshot.PromptSnapshotError as exc:
        raise InvalidConfigSnapshotError(str(exc)) from exc

    task = EvalTask(
        task_code=task_code,
        task_name=task_name,
        evaluation_mode=evaluation_mode,
        agent_version=agent_version,
        workflow_commit=workflow_commit,
        prompt_version=prompt_version,
        model_version=model_version,
        rule_version=rule_version,
        evaluator_version=evaluator_version,
        config_snapshot=config_snapshot,
        created_by=created_by,
    )
    session.add(task)
    await session.flush()

    total_cases = 0
    for version in versions:
        rows = (
            await session.execute(
                select(
                    EvalDatasetVersionCase.case_version_id,
                    EvalDatasetVersionCase.sequence,
                    EvalCaseVersion.input_data,
                    EvalCaseVersion.product_snapshot_id,
                )
                .join(
                    EvalCaseVersion,
                    EvalCaseVersion.id == EvalDatasetVersionCase.case_version_id,
                )
                .where(EvalDatasetVersionCase.dataset_version_id == version.id)
                .order_by(
                    EvalDatasetVersionCase.sequence,
                    EvalDatasetVersionCase.case_version_id,
                )
            )
        ).all()

        session.add(
            EvalTaskDataset(
                task_id=task.id,
                dataset_version_id=version.id,
                case_count=len(rows),
            )
        )
        for row in rows:
            session.add(
                EvalCaseRun(
                    task_id=task.id,
                    case_version_id=row.case_version_id,
                    attempt_no=1,
                    input_data=row.input_data,
                    product_snapshot_id=row.product_snapshot_id,
                )
            )
        total_cases += len(rows)

    task.total_cases = total_cases
    await session.flush()
    return task


async def get_task(session: AsyncSession, task_id: int) -> EvalTask:
    task = await session.get(EvalTask, task_id)
    if task is None:
        raise TaskNotFoundError(f"task {task_id} not found")
    return task


TASK_SORTS = {
    "id_desc": (EvalTask.id.desc(),),
    "id_asc": (EvalTask.id.asc(),),
    "created_at_desc": (EvalTask.created_at.desc(), EvalTask.id.desc()),
    "created_at_asc": (EvalTask.created_at.asc(), EvalTask.id.asc()),
    "completed_at_desc": (
        EvalTask.completed_at.desc().nulls_last(),
        EvalTask.id.desc(),
    ),
    "completed_at_asc": (
        EvalTask.completed_at.asc().nulls_last(),
        EvalTask.id.asc(),
    ),
}


def _task_conditions(
    *,
    evaluation_mode: str | None,
    status: str | None,
    keyword: str | None,
) -> list:
    conditions = []
    if evaluation_mode is not None:
        conditions.append(EvalTask.evaluation_mode == evaluation_mode)
    if status is not None:
        conditions.append(EvalTask.status == status)
    if keyword and keyword.strip():
        pattern = like_pattern(keyword)
        conditions.append(
            or_(
                EvalTask.task_code.ilike(pattern, escape="\\"),
                EvalTask.task_name.ilike(pattern, escape="\\"),
            )
        )
    return conditions


async def list_tasks(
    session: AsyncSession,
    *,
    evaluation_mode: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
    sort: str = "id_desc",
    limit: int = 20,
    offset: int = 0,
) -> list[EvalTask]:
    statement = select(EvalTask).where(
        *_task_conditions(
            evaluation_mode=evaluation_mode, status=status, keyword=keyword
        )
    )
    order = TASK_SORTS.get(sort, TASK_SORTS["id_desc"])
    result = await session.execute(
        statement.order_by(*order).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def count_tasks(
    session: AsyncSession,
    *,
    evaluation_mode: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
) -> int:
    statement = select(func.count()).select_from(EvalTask).where(
        *_task_conditions(
            evaluation_mode=evaluation_mode, status=status, keyword=keyword
        )
    )
    return int(await session.scalar(statement) or 0)


async def list_task_datasets(
    session: AsyncSession, task_id: int
) -> list[EvalTaskDataset]:
    await get_task(session, task_id)
    result = await session.execute(
        select(EvalTaskDataset)
        .where(EvalTaskDataset.task_id == task_id)
        .order_by(EvalTaskDataset.id)
    )
    return list(result.scalars().all())


async def list_case_runs(
    session: AsyncSession,
    task_id: int,
    *,
    run_status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[EvalCaseRun]:
    await get_task(session, task_id)
    statement = select(EvalCaseRun).where(EvalCaseRun.task_id == task_id)
    if run_status is not None:
        statement = statement.where(EvalCaseRun.run_status == run_status)
    result = await session.execute(
        statement.order_by(EvalCaseRun.id).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def start_task(session: AsyncSession, task_id: int) -> EvalTask:
    """PENDING -> RUNNING，重复启动返回状态冲突。"""

    result = await session.execute(
        update(EvalTask)
        .where(EvalTask.id == task_id, EvalTask.status == STATUS_PENDING)
        .values(status=STATUS_RUNNING, started_at=datetime.now(timezone.utc))
    )
    if result.rowcount == 0:
        task = await get_task(session, task_id)
        raise InvalidTaskStateError(
            f"task {task_id} is {task.status}, only PENDING can start"
        )
    return await get_task(session, task_id)


async def complete_task(session: AsyncSession, task_id: int) -> EvalTask:
    """RUNNING -> 终态，一次性写入聚合计数与门禁结果。"""

    task = await get_task(session, task_id)
    if task.status != STATUS_RUNNING:
        raise InvalidTaskStateError(
            f"task {task_id} is {task.status}, only RUNNING can complete"
        )

    status_counts = (
        await session.execute(
            select(EvalCaseRun.run_status, func.count())
            .where(EvalCaseRun.task_id == task_id)
            .group_by(EvalCaseRun.run_status)
        )
    ).all()
    counts = {row[0]: row[1] for row in status_counts}
    total_cases = sum(counts.values())
    success_cases = counts.get(STATUS_SUCCESS, 0)
    failed_cases = counts.get(STATUS_FAILED, 0) + counts.get("TIMEOUT", 0)

    passed_cases = await session.scalar(
        text(
            f"""
            select count(*) from (
                select r.case_run_id
                from eval_result r
                join eval_case_run cr on cr.id = r.case_run_id
                where cr.task_id = :task_id and {NON_REPLAY_RESULT_SQL}
                group by r.case_run_id
                having bool_and(r.status = 'PASS')
            ) t
            """
        ),
        {"task_id": task_id},
    )
    has_failure = await session.scalar(
        text(
            f"""
            select count(*) from (
                select r.case_run_id
                from eval_result r
                join eval_case_run cr on cr.id = r.case_run_id
                where cr.task_id = :task_id and {NON_REPLAY_RESULT_SQL} and r.status = 'FAIL'
                group by r.case_run_id
            ) t
            """
        ),
        {"task_id": task_id},
    )

    final_status = STATUS_FAILED if failed_cases else STATUS_SUCCESS
    gate_status = evaluate_gate(passed_cases or 0, has_failure or 0, total_cases, (task.config_snapshot or {}).get("gate") or None)

    result = await session.execute(
        update(EvalTask)
        .where(EvalTask.id == task_id, EvalTask.status == STATUS_RUNNING)
        .values(
            status=final_status,
            completed_at=datetime.now(timezone.utc),
            total_cases=total_cases,
            success_cases=success_cases,
            failed_cases=failed_cases,
            passed_cases=passed_cases or 0,
            gate_status=gate_status,
        )
    )
    if result.rowcount == 0:
        raise InvalidTaskStateError(f"task {task_id} is no longer RUNNING")

    # UPDATE 走的是 Core 语句，强制从库里重新加载，避免返回过期的 ORM 属性
    refreshed = await session.execute(
        select(EvalTask)
        .where(EvalTask.id == task_id)
        .execution_options(populate_existing=True)
    )
    return refreshed.scalar_one()
