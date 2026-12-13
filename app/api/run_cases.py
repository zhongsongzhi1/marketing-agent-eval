"""线上运行沉淀候选用例：把真实运行转成待审核用例版本。"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.case import CandidateCaseCreate, CandidateCaseRead
from app.services import case_import_service
from app.services.case_import_service import (
    AgentRunNotFoundError,
    CandidateCaseExistsError,
    CaseImportError,
)

router = APIRouter(prefix="/runs", tags=["Runs"])


@router.post(
    "/{agent_run_id}/candidate-case",
    response_model=CandidateCaseRead,
    status_code=201,
)
async def create_candidate_case(
    agent_run_id: int, payload: CandidateCaseCreate, db: AsyncSession = Depends(get_db)
):
    try:
        case, case_version = await case_import_service.create_candidate_case_from_run(
            db,
            agent_run_id,
            case_code=payload.case_code,
            case_name=payload.case_name,
            category=payload.category,
        )
        await db.commit()
    except CaseImportError as exc:
        await db.rollback()
        if isinstance(exc, AgentRunNotFoundError):
            status = 404
        elif isinstance(exc, CandidateCaseExistsError):
            status = 409
        else:
            status = 400
        raise HTTPException(status_code=status, detail=str(exc))
    return CandidateCaseRead(case=case, case_version=case_version)
