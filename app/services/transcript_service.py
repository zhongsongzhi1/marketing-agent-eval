"""Agent 执行事件账本：追加事件、读取事件、计算并回写事件链哈希。"""

import hashlib
import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentEvent, AgentRun

EVENT_TYPES = ("INPUT", "OUTPUT", "NODE", "TOOL_CALL", "RETRIEVAL", "ERROR")


class TranscriptError(ValueError):
    """账本业务规则错误，API 层据此映射为 4xx。"""


class AgentRunNotFoundError(TranscriptError):
    pass


def canonical_payload_hash(payload: dict) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_ledger_hash(events: list[AgentEvent]) -> str:
    chain = "".join(
        event.payload_hash for event in sorted(events, key=lambda item: item.sequence)
    )
    return hashlib.sha256(chain.encode("utf-8")).hexdigest()


async def append_event(
    session: AsyncSession,
    agent_run_id: int,
    event_type: str,
    payload: dict,
    *,
    node_name: str | None = None,
    tool_name: str | None = None,
    occurred_at: datetime | None = None,
) -> AgentEvent:
    if event_type not in EVENT_TYPES:
        raise TranscriptError(
            f"unsupported event_type {event_type}, expected one of {EVENT_TYPES}"
        )
    if await session.get(AgentRun, agent_run_id) is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    current = await session.scalar(
        select(func.max(AgentEvent.sequence)).where(
            AgentEvent.agent_run_id == agent_run_id
        )
    )
    event = AgentEvent(
        agent_run_id=agent_run_id,
        sequence=int(current or 0) + 1,
        event_type=event_type,
        node_name=node_name,
        tool_name=tool_name,
        payload=payload,
        payload_hash=canonical_payload_hash(payload),
        occurred_at=occurred_at,
    )
    session.add(event)
    await session.flush()
    return event


async def list_events(
    session: AsyncSession, agent_run_id: int, *, limit: int | None = None
) -> list[AgentEvent]:
    if await session.get(AgentRun, agent_run_id) is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    statement = (
        select(AgentEvent)
        .where(AgentEvent.agent_run_id == agent_run_id)
        .order_by(AgentEvent.sequence)
    )
    if limit is not None:
        statement = statement.limit(limit)
    result = await session.execute(statement)
    return list(result.scalars().all())


async def finalize_ledger(session: AsyncSession, agent_run_id: int) -> str:
    agent_run = await session.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    agent_run.ledger_hash = compute_ledger_hash(await list_events(session, agent_run_id))
    await session.flush()
    return agent_run.ledger_hash
