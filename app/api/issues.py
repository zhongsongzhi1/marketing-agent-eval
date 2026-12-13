from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.diagnosis import (
    DiagnoseRequest,
    DiagnosisRead,
    RegressionCaseRead,
    RegressionCaseRequest,
)
from app.schemas.issue import (
    IssueAnalysisCreate,
    IssueAnalysisRead,
    IssueCaseLinkCreate,
    IssueCaseLinkRead,
    IssueCreate,
    IssueEvidenceCreate,
    IssueEvidenceRead,
    IssueRead,
    IssueUpdate,
)
from app.services import case_service, diagnosis_service, issue_service
from app.services.issue_service import (
    IssueAlreadyExistsError,
    IssueNotFoundError,
    IssueServiceError,
    ResultNotFailedError,
)


router = APIRouter(prefix="/issues", tags=["Issues"])


def _to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, IssueNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (IssueAlreadyExistsError, ResultNotFailedError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, IssueServiceError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post("", response_model=IssueRead, status_code=201)
async def create_issue(payload: IssueCreate, db: AsyncSession = Depends(get_db)):
    try:
        issue = await issue_service.create_issue(
            db,
            title=payload.title,
            business_issue_type=payload.business_issue_type,
            severity=payload.severity,
            description=payload.description,
            issue_code=payload.issue_code,
            source_type=payload.source_type,
            source_run_id=payload.source_run_id,
            source_case_run_id=payload.source_case_run_id,
            source_eval_result_id=payload.source_eval_result_id,
            assignee=payload.assignee,
        )
        await db.commit()
    except IssueServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="issue_code already exists")
    return issue


@router.post("/from-result/{eval_result_id}", response_model=IssueRead, status_code=201)
async def create_issue_from_result(
    eval_result_id: int, db: AsyncSession = Depends(get_db)
):
    try:
        issue, _ = await issue_service.create_issue_from_result(db, eval_result_id)
        await db.commit()
    except IssueServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="issue already exists for this eval result"
        )
    return issue


@router.get("", response_model=list[IssueRead])
async def list_issues(
    status: str | None = None,
    severity: str | None = None,
    business_issue_type: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    return await issue_service.list_issues(
        db,
        status=status,
        severity=severity,
        business_issue_type=business_issue_type,
        limit=limit,
        offset=offset,
    )


@router.get("/{issue_id}", response_model=IssueRead)
async def get_issue(issue_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await issue_service.get_issue(db, issue_id)
    except IssueNotFoundError as exc:
        raise _to_http_error(exc)


@router.patch("/{issue_id}", response_model=IssueRead)
async def update_issue(
    issue_id: int, payload: IssueUpdate, db: AsyncSession = Depends(get_db)
):
    try:
        issue = await issue_service.update_issue(
            db,
            issue_id,
            title=payload.title,
            severity=payload.severity,
            status=payload.status,
            description=payload.description,
            assignee=payload.assignee,
            confirmed_root_cause=payload.confirmed_root_cause,
        )
        await db.commit()
        # updated_at 由数据库 onupdate 生成，刷新后才能序列化
        await db.refresh(issue)
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return issue


@router.post("/{issue_id}/evidence", response_model=IssueEvidenceRead, status_code=201)
async def add_evidence(
    issue_id: int, payload: IssueEvidenceCreate, db: AsyncSession = Depends(get_db)
):
    try:
        evidence = await issue_service.add_evidence(
            db, issue_id, **payload.model_dump()
        )
        await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return evidence


@router.get("/{issue_id}/evidence", response_model=list[IssueEvidenceRead])
async def list_evidence(issue_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await issue_service.list_evidence(db, issue_id)
    except IssueNotFoundError as exc:
        raise _to_http_error(exc)


@router.post("/{issue_id}/analyses", response_model=IssueAnalysisRead, status_code=201)
async def add_analysis(
    issue_id: int, payload: IssueAnalysisCreate, db: AsyncSession = Depends(get_db)
):
    try:
        analysis = await issue_service.add_analysis(
            db, issue_id, **payload.model_dump()
        )
        await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return analysis


@router.get("/{issue_id}/analyses", response_model=list[IssueAnalysisRead])
async def list_analyses(issue_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await issue_service.list_analyses(db, issue_id)
    except IssueNotFoundError as exc:
        raise _to_http_error(exc)


@router.post("/{issue_id}/cases", response_model=IssueCaseLinkRead, status_code=201)
async def link_case(
    issue_id: int, payload: IssueCaseLinkCreate, db: AsyncSession = Depends(get_db)
):
    try:
        link = await issue_service.link_case(
            db,
            issue_id,
            case_id=payload.case_id,
            relation_type=payload.relation_type,
            case_version_id=payload.case_version_id,
        )
        await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="case already linked with this relation type"
        )
    return link


@router.get("/{issue_id}/cases", response_model=list[IssueCaseLinkRead])
async def list_issue_cases(issue_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await issue_service.list_issue_cases(db, issue_id)
    except IssueNotFoundError as exc:
        raise _to_http_error(exc)


@router.post("/{issue_id}/diagnose", response_model=DiagnosisRead)
async def diagnose_issue(
    issue_id: int,
    payload: DiagnoseRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    try:
        report = await diagnosis_service.diagnose_issue(
            db, issue_id, use_llm=payload.use_llm if payload else True
        )
        await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except diagnosis_service.DiagnosisError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    return report


@router.post(
    "/{issue_id}/regression-case", response_model=RegressionCaseRead, status_code=201
)
async def create_regression_case(
    issue_id: int,
    payload: RegressionCaseRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    try:
        case, version = await diagnosis_service.create_regression_case_from_issue(
            db,
            issue_id,
            case_code=payload.case_code if payload else None,
            tags=payload.tags if payload else None,
        )
        tags = [item.tag for item in await case_service.list_tags(db, case.id)]
        await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    except diagnosis_service.IssueNotDiagnosableError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except diagnosis_service.DiagnosisError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="case_code already exists")
    return {
        "issue_id": issue_id,
        "case_id": case.id,
        "case_code": case.case_code,
        "case_name": case.case_name,
        "category": case.category,
        "case_version_id": version.id,
        "version": version.version,
        "tags": tags,
    }
