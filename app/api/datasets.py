from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.dataset import (
    DatasetCreate,
    DatasetRead,
    DatasetUpdate,
    DatasetVersionCaseAdd,
    DatasetVersionCreate,
    DatasetVersionRead,
    DatasetVersionVerifyResult,
)
from app.services import dataset_service
from app.services.dataset_service import (
    DatasetNotFoundError,
    DatasetServiceError,
    EmptyVersionError,
    VersionNotDraftError,
)


router = APIRouter(prefix="/datasets", tags=["Datasets"])


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DatasetNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, VersionNotDraftError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, EmptyVersionError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("", response_model=DatasetRead, status_code=201)
async def create_dataset(payload: DatasetCreate, db: AsyncSession = Depends(get_db)):
    try:
        dataset = await dataset_service.create_dataset(
            db,
            dataset_code=payload.dataset_code,
            dataset_name=payload.dataset_name,
            description=payload.description,
            dataset_type=payload.dataset_type,
            created_by=payload.created_by,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="dataset_code already exists")
    return dataset


@router.get("", response_model=list[DatasetRead])
async def list_datasets(
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    return await dataset_service.list_datasets(db, limit=limit, offset=offset)


@router.get("/{dataset_id}", response_model=DatasetRead)
async def get_dataset(dataset_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await dataset_service.get_dataset(db, dataset_id)
    except DatasetNotFoundError as exc:
        raise _to_http_error(exc)


@router.patch("/{dataset_id}", response_model=DatasetRead)
async def update_dataset(
    dataset_id: int, payload: DatasetUpdate, db: AsyncSession = Depends(get_db)
):
    try:
        dataset = await dataset_service.update_dataset(
            db,
            dataset_id,
            dataset_name=payload.dataset_name,
            description=payload.description,
            status=payload.status,
        )
        await db.commit()
    except DatasetNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return dataset


@router.post("/{dataset_id}/versions", response_model=DatasetVersionRead, status_code=201)
async def create_version(
    dataset_id: int, payload: DatasetVersionCreate, db: AsyncSession = Depends(get_db)
):
    try:
        version = await dataset_service.create_version(
            db,
            dataset_id,
            version=payload.version,
            description=payload.description,
            created_by=payload.created_by,
        )
        await db.commit()
    except DatasetNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="version already exists in this dataset")
    return version


@router.get("/{dataset_id}/versions", response_model=list[DatasetVersionRead])
async def list_versions(
    dataset_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await dataset_service.list_versions(
            db, dataset_id, limit=limit, offset=offset
        )
    except DatasetNotFoundError as exc:
        raise _to_http_error(exc)


@router.get("/{dataset_id}/versions/{dataset_version_id}", response_model=DatasetVersionRead)
async def get_version(
    dataset_id: int, dataset_version_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        return await dataset_service.get_version(db, dataset_id, dataset_version_id)
    except DatasetNotFoundError as exc:
        raise _to_http_error(exc)


@router.post(
    "/{dataset_id}/versions/{dataset_version_id}/cases",
    response_model=DatasetVersionRead,
    status_code=201,
)
async def add_case_version(
    dataset_id: int,
    dataset_version_id: int,
    payload: DatasetVersionCaseAdd,
    db: AsyncSession = Depends(get_db),
):
    try:
        version = await dataset_service.get_version(db, dataset_id, dataset_version_id)
        await dataset_service.add_case(
            db, version.id, payload.case_version_id, payload.sequence
        )
        await db.commit()
    except DatasetNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except VersionNotDraftError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except DatasetServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="case_version already linked to this dataset version"
        )
    return version


@router.delete(
    "/{dataset_id}/versions/{dataset_version_id}/cases/{case_version_id}",
    status_code=204,
)
async def remove_case_version(
    dataset_id: int,
    dataset_version_id: int,
    case_version_id: int,
    db: AsyncSession = Depends(get_db),
):
    try:
        version = await dataset_service.get_version(db, dataset_id, dataset_version_id)
        await dataset_service.remove_case(db, version.id, case_version_id)
        await db.commit()
    except DatasetNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except VersionNotDraftError as exc:
        await db.rollback()
        raise _to_http_error(exc)


@router.post(
    "/{dataset_id}/versions/{dataset_version_id}/publish",
    response_model=DatasetVersionRead,
)
async def publish_version(
    dataset_id: int, dataset_version_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        version = await dataset_service.get_version(db, dataset_id, dataset_version_id)
        published = await dataset_service.publish(db, version.id)
        await db.commit()
    except (DatasetNotFoundError, VersionNotDraftError, EmptyVersionError) as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return published


@router.get(
    "/{dataset_id}/versions/{dataset_version_id}/verify",
    response_model=DatasetVersionVerifyResult,
)
async def verify_version(
    dataset_id: int, dataset_version_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        version = await dataset_service.get_version(db, dataset_id, dataset_version_id)
        computed = await dataset_service.compute_content_hash(db, version.id)
    except DatasetNotFoundError as exc:
        raise _to_http_error(exc)
    return DatasetVersionVerifyResult(
        dataset_version_id=version.id,
        status=version.status,
        case_count=version.case_count,
        content_hash=version.content_hash,
        computed_hash=computed,
        consistent=version.content_hash == computed,
    )
