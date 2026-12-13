from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ChangeCreate(BaseModel):
    change_code: str | None = Field(default=None, max_length=64)
    change_type: str = Field(pattern="^(CREATE|UPDATE|ROLLBACK)$")
    object_type: str = Field(pattern="^(PROMPT|MODEL|AGENT_WORKFLOW|RULE|PRODUCT_DATA)$")
    old_version: str | None = Field(default=None, max_length=128)
    new_version: str | None = Field(default=None, max_length=128)
    change_description: str | None = None
    affected_tags: list[str] | None = None
    commit_id: str | None = Field(default=None, max_length=128)
    created_by: str | None = Field(default=None, max_length=64)


class ChangeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    change_code: str
    change_type: str
    object_type: str
    old_version: str | None
    new_version: str | None
    change_description: str | None
    affected_tags: list | None
    commit_id: str | None
    created_by: str | None
    created_at: datetime


class ChangeTaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    change_id: int
    task_id: int
    relation_type: str | None
    created_at: datetime


class ChangeTaskLinkCreate(BaseModel):
    task_id: int
    relation_type: str = Field(default="MANUAL", pattern="^(TRIGGERED|MANUAL)$")


class RegressionTrigger(BaseModel):
    dataset_version_ids: list[int] = Field(min_length=1)
    task_name: str | None = Field(default=None, max_length=128)
    evaluation_mode: str = Field(default="REGRESSION", pattern="^(OFFLINE|ONLINE|REGRESSION)$")
    config_snapshot: dict | None = None
    created_by: str | None = Field(default=None, max_length=64)


class ImpactedCaseRead(BaseModel):
    case_id: int
    case_code: str
    case_name: str
    category: str
    matched_tags: list[str]
