from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner, get_agent_runner
from app.core.config import settings
from app.core.database import get_db
from app.core.worker_pool import execution_worker_pool, queue_metrics
from app.schemas.run import AgentRunRead, EvalResultRead
from app.schemas.task import CaseRunRead, TaskDispatchRead
from app.services import execution_service
from app.services.execution_service import (
    ExecutionNotFoundError,
    InvalidRunStateError,
)
from app.services.task_service import InvalidTaskStateError


router = APIRouter(prefix="/tasks", tags=["Execution"])
system_router = APIRouter(tags=["Execution"])


class CaseRunExecutionRead(BaseModel):
    case_run: CaseRunRead
    agent_run: AgentRunRead | None
    results: list[EvalResultRead]


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ExecutionNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (InvalidRunStateError, InvalidTaskStateError)):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("/{task_id}/runs/{case_run_id}/execute", response_model=CaseRunExecutionRead)
async def execute_case_run(
    task_id: int,
    case_run_id: int,
    db: AsyncSession = Depends(get_db),
    runner: AgentRunner = Depends(get_agent_runner),
):
    try:
        case_run, agent_run, results = await execution_service.execute_case_run(
            db, task_id=task_id, case_run_id=case_run_id, runner=runner
        )
        await db.commit()
    except (ExecutionNotFoundError, InvalidRunStateError) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return CaseRunExecutionRead(case_run=case_run, agent_run=agent_run, results=results)


@router.get("/{task_id}/runs/{case_run_id}/results", response_model=list[EvalResultRead])
async def list_case_run_results(
    task_id: int, case_run_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        return await execution_service.list_case_run_results(db, task_id, case_run_id)
    except ExecutionNotFoundError as exc:
        raise _to_http_error(exc)


@router.post("/{task_id}/execute", response_model=TaskDispatchRead, status_code=202)
async def execute_task(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    runner: AgentRunner = Depends(get_agent_runner),
):
    """把任务交给数据库队列：PENDING 行即可被任意 Worker 实例领取。"""

    try:
        pending_count, skipped = await execution_service.count_pending_runs(
            db, task_id=task_id
        )
        await db.commit()
    except (ExecutionNotFoundError, InvalidRunStateError) as exc:
        await db.rollback()
        raise _to_http_error(exc)

    execution_worker_pool.register_runner(task_id, runner)
    await execution_worker_pool.ensure_started(settings.QUEUE_INPROCESS_WORKERS)

    return TaskDispatchRead(
        task_id=task_id,
        task_status="RUNNING",
        dispatched_cases=pending_count,
        skipped_cases=skipped,
    )


@system_router.get("/queue/stats")
async def queue_stats(db: AsyncSession = Depends(get_db)):
    return {
        "workers": execution_worker_pool.stats(),
        "db": await queue_metrics(db),
    }
