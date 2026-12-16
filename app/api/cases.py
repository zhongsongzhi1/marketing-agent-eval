from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.case import (
    CaseCreate,
    CaseImportRequest,
    CaseImportResult,
    CaseRead,
    CaseTagCreate,
    CaseTagRead,
    CaseUpdate,
    CaseVersionApprovalUpdate,
    CaseVersionCreate,
    CaseVersionRead,
)
from app.services import case_import_service, case_service
from app.services.case_service import (
    ApprovalTransitionError,
    CaseNotFoundError,
    CaseServiceError,
)


router = APIRouter(prefix="/cases", tags=["Cases"])


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, CaseNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ApprovalTransitionError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, CaseServiceError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("", response_model=CaseRead, status_code=201)
async def create_case(payload: CaseCreate, db: AsyncSession = Depends(get_db)):
    try:
        case = await case_service.create_case(
            db,
            case_code=payload.case_code,
            case_name=payload.case_name,
            category=payload.category,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="case_code already exists")
    return case


@router.get("", response_model=list[CaseRead])
async def list_cases(
    category: str | None = None,
    status: str | None = None,
    approval_status: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    return await case_service.list_cases(
        db,
        category=category,
        status=status,
        approval_status=approval_status,
        limit=limit,
        offset=offset,
    )


@router.post("/import", response_model=CaseImportResult)
async def import_cases(payload: CaseImportRequest, db: AsyncSession = Depends(get_db)):
    result = await case_import_service.import_cases(db, payload.cases, created_by="api")
    await db.commit()
    return result


@router.get("/{case_id}", response_model=CaseRead)
async def get_case(case_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await case_service.get_case(db, case_id)
    except CaseNotFoundError as exc:
        raise _to_http_error(exc)


@router.patch("/{case_id}", response_model=CaseRead)
async def update_case(
    case_id: int, payload: CaseUpdate, db: AsyncSession = Depends(get_db)
):
    try:
        case = await case_service.update_case(
            db,
            case_id,
            case_name=payload.case_name,
            category=payload.category,
            status=payload.status,
        )
        await db.commit()
    except CaseNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return case


@router.post("/{case_id}/tags", response_model=CaseTagRead, status_code=201)
async def add_tag(case_id: int, payload: CaseTagCreate, db: AsyncSession = Depends(get_db)):
    try:
        case_tag = await case_service.add_tag(db, case_id, payload.tag)
        await db.commit()
    except CaseNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="tag already exists on this case")
    return case_tag


@router.get("/{case_id}/tags", response_model=list[CaseTagRead])
async def list_tags(case_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await case_service.list_tags(db, case_id)
    except CaseNotFoundError as exc:
        raise _to_http_error(exc)


@router.delete("/{case_id}/tags/{tag}", status_code=204)
async def remove_tag(case_id: int, tag: str, db: AsyncSession = Depends(get_db)):
    try:
        await case_service.remove_tag(db, case_id, tag)
        await db.commit()
    except CaseNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)


@router.post("/{case_id}/versions", response_model=CaseVersionRead, status_code=201)
async def create_version(
    case_id: int, payload: CaseVersionCreate, db: AsyncSession = Depends(get_db)
):
    try:
        case_version = await case_service.create_version(
            db,
            case_id,
            version=payload.version,
            input_data=payload.input_data,
            business_context=payload.business_context,
            expected_behavior=payload.expected_behavior,
            expected_params=payload.expected_params,
            expected_facts=payload.expected_facts,
            evaluation_specs=payload.evaluation_specs,
            product_snapshot_id=payload.product_snapshot_id,
            source=payload.source,
            created_by=payload.created_by,
        )
        await db.commit()
    except CaseNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="version already exists or product_snapshot_id is invalid",
        )
    return case_version


@router.get("/{case_id}/versions", response_model=list[CaseVersionRead])
async def list_versions(
    case_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await case_service.list_versions(db, case_id, limit=limit, offset=offset)
    except CaseNotFoundError as exc:
        raise _to_http_error(exc)


@router.get("/{case_id}/versions/{case_version_id}", response_model=CaseVersionRead)
async def get_version(
    case_id: int, case_version_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        return await case_service.get_version(db, case_id, case_version_id)
    except CaseNotFoundError as exc:
        raise _to_http_error(exc)


version_router = APIRouter(prefix="/case-versions", tags=["Cases"])


@version_router.patch("/{case_version_id}/approval", response_model=CaseVersionRead)
async def approve_case_version(
    case_version_id: int,
    payload: CaseVersionApprovalUpdate,
    db: AsyncSession = Depends(get_db),
):
    try:
        version = await case_service.set_approval_status(
            db, case_version_id, payload.approval_status,
            approved_by=payload.approved_by,
        )
        await db.commit()
    except CaseServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return version
