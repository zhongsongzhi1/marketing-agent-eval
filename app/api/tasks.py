from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.task import (
    CaseRunRead,
    TaskCreate,
    TaskDatasetRead,
    TaskRead,
)
from app.services import task_service
from app.services.task_service import (
    DatasetVersionNotPublishedError,
    InvalidTaskStateError,
    TaskNotFoundError,
    TaskServiceError,
)


router = APIRouter(prefix="/tasks", tags=["Tasks"])


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, TaskNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (DatasetVersionNotPublishedError, InvalidTaskStateError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, TaskServiceError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("", response_model=TaskRead, status_code=201)
async def create_task(payload: TaskCreate, db: AsyncSession = Depends(get_db)):
    try:
        task = await task_service.create_task(
            db,
            task_code=payload.task_code,
            task_name=payload.task_name,
            evaluation_mode=payload.evaluation_mode,
            dataset_version_ids=payload.dataset_version_ids,
            config_snapshot=payload.config_snapshot,
            agent_version=payload.agent_version,
            workflow_commit=payload.workflow_commit,
            prompt_version=payload.prompt_version,
            model_version=payload.model_version,
            rule_version=payload.rule_version,
            evaluator_version=payload.evaluator_version,
            created_by=payload.created_by,
        )
        await db.commit()
    except TaskServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="task_code already exists")
    return task


@router.get("", response_model=list[TaskRead])
async def list_tasks(
    evaluation_mode: str | None = None,
    status: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    return await task_service.list_tasks(
        db,
        evaluation_mode=evaluation_mode,
        status=status,
        limit=limit,
        offset=offset,
    )


@router.get("/{task_id}", response_model=TaskRead)
async def get_task(task_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.get_task(db, task_id)
    except TaskNotFoundError as exc:
        raise _to_http_error(exc)


@router.get("/{task_id}/datasets", response_model=list[TaskDatasetRead])
async def list_task_datasets(task_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.list_task_datasets(db, task_id)
    except TaskNotFoundError as exc:
        raise _to_http_error(exc)


@router.get("/{task_id}/runs", response_model=list[CaseRunRead])
async def list_case_runs(
    task_id: int,
    run_status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await task_service.list_case_runs(
            db, task_id, run_status=run_status, limit=limit, offset=offset
        )
    except TaskNotFoundError as exc:
        raise _to_http_error(exc)


@router.post("/{task_id}/start", response_model=TaskRead)
async def start_task(task_id: int, db: AsyncSession = Depends(get_db)):
    try:
        task = await task_service.start_task(db, task_id)
        await db.commit()
    except (TaskNotFoundError, InvalidTaskStateError) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return task


@router.post("/{task_id}/complete", response_model=TaskRead)
async def complete_task(task_id: int, db: AsyncSession = Depends(get_db)):
    try:
        task = await task_service.complete_task(db, task_id)
        await db.commit()
    except (TaskNotFoundError, InvalidTaskStateError) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return task
