from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class TaskCreate(BaseModel):
    task_code: str = Field(min_length=1, max_length=64)
    task_name: str = Field(min_length=1, max_length=128)
    evaluation_mode: str = Field(pattern="^(OFFLINE|ONLINE|REGRESSION)$")
    dataset_version_ids: list[int] = Field(min_length=1)
    # 任务必须固定完整配置，不接受空对象
    config_snapshot: dict = Field(min_length=1)
    agent_version: str | None = Field(default=None, max_length=64)
    workflow_commit: str | None = Field(default=None, max_length=128)
    prompt_version: str | None = Field(default=None, max_length=64)
    model_version: str | None = Field(default=None, max_length=128)
    rule_version: str | None = Field(default=None, max_length=64)
    evaluator_version: str | None = Field(default=None, max_length=64)
    created_by: str | None = Field(default=None, max_length=64)


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_code: str
    task_name: str
    evaluation_mode: str
    status: str
    agent_version: str | None
    workflow_commit: str | None
    prompt_version: str | None
    model_version: str | None
    rule_version: str | None
    evaluator_version: str | None
    config_snapshot: dict
    total_cases: int
    success_cases: int
    failed_cases: int
    passed_cases: int
    gate_status: str | None
    created_by: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime


class TaskDatasetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: int
    dataset_version_id: int
    case_count: int
    created_at: datetime


class CaseRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: int
    case_version_id: int
    attempt_no: int
    run_status: str
    retry_count: int
    input_data: dict | None
    output_data: dict | None
    product_snapshot_id: int | None
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    error_message: str | None
    created_at: datetime


class TaskDispatchRead(BaseModel):
    task_id: int
    task_status: str
    dispatched_cases: int
    skipped_cases: int
