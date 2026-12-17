from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class AgentRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    run_code: str
    case_run_id: int | None
    source_run_id: int | None = None
    run_mode: str
    status: str
    agent_version: str | None
    prompt_version: str | None
    model_version: str | None
    trace_id: str | None
    prompt_hash: str | None = None
    prompt_content: str | None = None
    output_data: dict | None
    token_usage: dict | None
    duration_ms: int | None
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None


class EvalResultRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_run_id: int | None
    agent_run_id: int | None
    evaluator_name: str
    evaluator_type: str
    metric_name: str
    score: Decimal | None
    status: str
    details: dict | None
    evaluator_version: str | None
    duration_ms: int | None
    created_at: datetime
