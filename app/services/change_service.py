"""变更回归服务：登记变更、按标签评估影响面、触发回归任务。"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentChangeRecord, AgentChangeTask, EvalCase, EvalCaseTag, EvalTask
from app.services import task_service

TASK_VERSION_FIELD = {
    "PROMPT": "prompt_version",
    "MODEL": "model_version",
    "RULE": "rule_version",
    "AGENT_WORKFLOW": "agent_version",
}


class ChangeServiceError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class ChangeNotFoundError(ChangeServiceError):
    pass


@dataclass
class ImpactedCase:
    case_id: int
    case_code: str
    case_name: str
    category: str
    matched_tags: list[str]


def _new_change_code() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"CHG-{stamp}-{uuid.uuid4().hex[:6].upper()}"


async def get_change(session: AsyncSession, change_id: int) -> AgentChangeRecord:
    change = await session.get(AgentChangeRecord, change_id)
    if change is None:
        raise ChangeNotFoundError(f"change {change_id} not found")
    return change


async def create_change(
    session: AsyncSession,
    *,
    change_code: str | None = None,
    change_type: str,
    object_type: str,
    old_version: str | None = None,
    new_version: str | None = None,
    change_description: str | None = None,
    affected_tags: list[str] | None = None,
    commit_id: str | None = None,
    created_by: str | None = None,
) -> AgentChangeRecord:
    change = AgentChangeRecord(
        change_code=change_code or _new_change_code(),
        change_type=change_type,
        object_type=object_type,
        old_version=old_version,
        new_version=new_version,
        change_description=change_description,
        affected_tags=affected_tags,
        commit_id=commit_id,
        created_by=created_by,
    )
    session.add(change)
    await session.flush()
    return change


async def list_changes(
    session: AsyncSession,
    *,
    change_type: str | None = None,
    object_type: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[AgentChangeRecord]:
    statement = select(AgentChangeRecord)
    if change_type is not None:
        statement = statement.where(AgentChangeRecord.change_type == change_type)
    if object_type is not None:
        statement = statement.where(AgentChangeRecord.object_type == object_type)
    result = await session.execute(
        statement.order_by(AgentChangeRecord.id.desc()).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def find_impacted_cases(
    session: AsyncSession, change_id: int
) -> list[ImpactedCase]:
    """按 affected_tags 与用例标签的交集给出影响范围。"""

    change = await get_change(session, change_id)
    tags = change.affected_tags or []
    if not tags:
        return []

    rows = (
        await session.execute(
            select(EvalCase.id, EvalCase.case_code, EvalCase.case_name, EvalCase.category, EvalCaseTag.tag)
            .join(EvalCaseTag, EvalCaseTag.case_id == EvalCase.id)
            .where(EvalCaseTag.tag.in_(tags))
            .order_by(EvalCase.id)
        )
    ).all()

    grouped: dict[int, ImpactedCase] = {}
    for case_id, case_code, case_name, category, tag in rows:
        if case_id not in grouped:
            grouped[case_id] = ImpactedCase(
                case_id=case_id,
                case_code=case_code,
                case_name=case_name,
                category=category,
                matched_tags=[],
            )
        grouped[case_id].matched_tags.append(tag)
    return list(grouped.values())


async def trigger_regression(
    session: AsyncSession,
    change_id: int,
    *,
    dataset_version_ids: list[int],
    task_name: str | None = None,
    evaluation_mode: str = "REGRESSION",
    config_snapshot: dict | None = None,
    created_by: str | None = None,
) -> tuple[EvalTask, AgentChangeTask]:
    """基于变更创建回归任务，并登记变更-任务关联。"""

    change = await get_change(session, change_id)

    snapshot = config_snapshot or {
        "agent": {"version": change.new_version or change.old_version},
        "change": {
            "change_code": change.change_code,
            "change_type": change.change_type,
            "object_type": change.object_type,
            "old_version": change.old_version,
            "new_version": change.new_version,
            "commit_id": change.commit_id,
        },
    }

    version_field = TASK_VERSION_FIELD.get(change.object_type)
    version_kwargs = {version_field: change.new_version} if version_field else {}

    task = await task_service.create_task(
        session,
        task_code=f"REG-{change.change_code}-{uuid.uuid4().hex[:4].upper()}",
        task_name=task_name or f"{change.change_code} 回归验证",
        evaluation_mode=evaluation_mode,
        dataset_version_ids=dataset_version_ids,
        config_snapshot=snapshot,
        created_by=created_by,
        **version_kwargs,
    )

    link = AgentChangeTask(
        change_id=change.id,
        task_id=task.id,
        relation_type="TRIGGERED",
    )
    session.add(link)
    await session.flush()
    return task, link


async def link_task(
    session: AsyncSession,
    change_id: int,
    *,
    task_id: int,
    relation_type: str = "MANUAL",
) -> AgentChangeTask:
    await get_change(session, change_id)
    task = await session.get(EvalTask, task_id)
    if task is None:
        raise ChangeNotFoundError(f"task {task_id} not found")

    link = AgentChangeTask(
        change_id=change_id, task_id=task_id, relation_type=relation_type
    )
    session.add(link)
    await session.flush()
    return link


async def list_change_tasks(
    session: AsyncSession, change_id: int
) -> list[AgentChangeTask]:
    await get_change(session, change_id)
    result = await session.execute(
        select(AgentChangeTask)
        .where(AgentChangeTask.change_id == change_id)
        .order_by(AgentChangeTask.id)
    )
    return list(result.scalars().all())
