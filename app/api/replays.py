"""运行回放与复现接口：事件账本读写、历史回放、结果复现。"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner, get_agent_runner
from app.core.database import get_db
from app.models import AgentRun
from app.schemas.run import AgentRunRead, EvalResultRead
from app.services import replay_service, transcript_service

router = APIRouter(prefix="/runs", tags=["Replay"])


class AgentEventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=32)
    payload: dict = Field(default_factory=dict)
    node_name: str | None = Field(default=None, max_length=128)
    tool_name: str | None = Field(default=None, max_length=128)


class AgentEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    agent_run_id: int
    sequence: int
    event_type: str
    node_name: str | None
    tool_name: str | None
    payload: dict
    payload_hash: str
    occurred_at: datetime | None
    created_at: datetime


class ReplayRequest(BaseModel):
    config: dict | None = None


class TranscriptRead(BaseModel):
    agent_run: AgentRunRead
    events: list[dict]
    ledger_hash: str | None


@router.get("/{agent_run_id}/events", response_model=list[AgentEventRead])
async def list_run_events(
    agent_run_id: int,
    limit: int = Query(default=500, ge=1, le=2000),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await transcript_service.list_events(db, agent_run_id, limit=limit)
    except transcript_service.AgentRunNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{agent_run_id}/events", response_model=AgentEventRead, status_code=201)
async def append_run_event(agent_run_id: int, payload: AgentEventCreate, db: AsyncSession = Depends(get_db)):
    try:
        event = await transcript_service.append_event(db, agent_run_id, payload.event_type, payload.payload, node_name=payload.node_name, tool_name=payload.tool_name)
        await transcript_service.finalize_ledger(db, agent_run_id)
        await db.commit()
    except transcript_service.AgentRunNotFoundError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except transcript_service.TranscriptError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except IntegrityError:
        # 并发上报命中 (agent_run_id, sequence) 唯一约束，交由调用方重试
        await db.rollback()
        raise HTTPException(status_code=409, detail="concurrent event append, retry")
    return event


@router.get("/{agent_run_id}/transcript", response_model=TranscriptRead)
async def get_run_transcript(agent_run_id: int, db: AsyncSession = Depends(get_db)):
    agent_run = await db.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise HTTPException(status_code=404, detail=f"agent run {agent_run_id} not found")
    events = await transcript_service.list_events(db, agent_run_id)
    return {
        "agent_run": AgentRunRead.model_validate(agent_run),
        "ledger_hash": agent_run.ledger_hash,
        "events": [
            AgentEventRead.model_validate(event).model_dump() for event in events
        ],
    }


@router.post("/{agent_run_id}/replay", status_code=201)
async def replay_run(agent_run_id: int, payload: ReplayRequest | None = None, db: AsyncSession = Depends(get_db), runner: AgentRunner = Depends(get_agent_runner)):
    try:
        # RUNNING 与最终状态的提交由 replay_service 负责，避免回放期间长事务
        replay, results = await replay_service.replay_agent_run(db, agent_run_id, runner, config=payload.config if payload else None)
    except replay_service.SourceRunNotFoundError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except replay_service.ReplayError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "source_agent_run_id": agent_run_id,
        "agent_run": AgentRunRead.model_validate(replay),
        "results": [EvalResultRead.model_validate(result) for result in results],
    }


@router.post("/{agent_run_id}/reproduce")
async def reproduce_run(agent_run_id: int, evaluator_version: str | None = None, db: AsyncSession = Depends(get_db)):
    try:
        return await replay_service.reproduce_results(db, agent_run_id, evaluator_version=evaluator_version)
    except replay_service.SourceRunNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except replay_service.ReplayError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
