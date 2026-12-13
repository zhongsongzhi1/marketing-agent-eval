from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.change import (
    ChangeCreate,
    ChangeRead,
    ChangeTaskLinkCreate,
    ChangeTaskRead,
    ImpactedCaseRead,
    RegressionTrigger,
)
from app.schemas.task import TaskRead
from app.services import change_service
from app.services.change_service import ChangeNotFoundError, ChangeServiceError
from app.services.task_service import (
    DatasetVersionNotPublishedError,
    TaskNotFoundError,
    TaskServiceError,
)


router = APIRouter(prefix="/changes", tags=["Changes"])


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (ChangeNotFoundError, TaskNotFoundError)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (DatasetVersionNotPublishedError,)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (ChangeServiceError, TaskServiceError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("", response_model=ChangeRead, status_code=201)
async def create_change(payload: ChangeCreate, db: AsyncSession = Depends(get_db)):
    try:
        change = await change_service.create_change(db, **payload.model_dump())
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="change_code already exists")
    return change


@router.get("", response_model=list[ChangeRead])
async def list_changes(
    change_type: str | None = None,
    object_type: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    return await change_service.list_changes(
        db,
        change_type=change_type,
        object_type=object_type,
        limit=limit,
        offset=offset,
    )


@router.get("/{change_id}", response_model=ChangeRead)
async def get_change(change_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await change_service.get_change(db, change_id)
    except ChangeNotFoundError as exc:
        raise _to_http_error(exc)


@router.get("/{change_id}/impacted-cases", response_model=list[ImpactedCaseRead])
async def list_impacted_cases(change_id: int, db: AsyncSession = Depends(get_db)):
    try:
        cases = await change_service.find_impacted_cases(db, change_id)
    except ChangeNotFoundError as exc:
        raise _to_http_error(exc)
    return [
        ImpactedCaseRead(
            case_id=item.case_id,
            case_code=item.case_code,
            case_name=item.case_name,
            category=item.category,
            matched_tags=item.matched_tags,
        )
        for item in cases
    ]


@router.post("/{change_id}/regression", response_model=TaskRead, status_code=201)
async def trigger_regression(
    change_id: int, payload: RegressionTrigger, db: AsyncSession = Depends(get_db)
):
    try:
        task, _ = await change_service.trigger_regression(
            db,
            change_id,
            dataset_version_ids=payload.dataset_version_ids,
            task_name=payload.task_name,
            evaluation_mode=payload.evaluation_mode,
            config_snapshot=payload.config_snapshot,
            created_by=payload.created_by,
        )
        await db.commit()
    except (
        ChangeNotFoundError,
        TaskNotFoundError,
        DatasetVersionNotPublishedError,
        ChangeServiceError,
        TaskServiceError,
    ) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="regression task conflict")
    return task


@router.post("/{change_id}/tasks", response_model=ChangeTaskRead, status_code=201)
async def link_task(
    change_id: int, payload: ChangeTaskLinkCreate, db: AsyncSession = Depends(get_db)
):
    try:
        link = await change_service.link_task(
            db,
            change_id,
            task_id=payload.task_id,
            relation_type=payload.relation_type,
        )
        await db.commit()
    except (ChangeNotFoundError, ChangeServiceError) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="task already linked to this change")
    return link


@router.get("/{change_id}/tasks", response_model=list[ChangeTaskRead])
async def list_change_tasks(change_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await change_service.list_change_tasks(db, change_id)
    except ChangeNotFoundError as exc:
        raise _to_http_error(exc)
