from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CaseCreate(BaseModel):
    case_code: str = Field(min_length=1, max_length=64)
    case_name: str = Field(min_length=1, max_length=128)
    category: str = Field(min_length=1, max_length=64)


class CaseUpdate(BaseModel):
    case_name: str | None = Field(default=None, min_length=1, max_length=128)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    status: str | None = Field(default=None, max_length=32)


class CaseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_code: str
    case_name: str
    category: str
    status: str
    created_at: datetime
    updated_at: datetime


class CaseTagCreate(BaseModel):
    tag: str = Field(min_length=1, max_length=64)


class CaseTagRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_id: int
    tag: str


class CaseVersionCreate(BaseModel):
    version: int | None = Field(default=None, ge=1)
    input_data: dict
    business_context: dict | None = None
    expected_behavior: dict | None = None
    expected_params: dict | None = None
    expected_facts: dict | None = None
    evaluation_specs: dict | None = None
    product_snapshot_id: int | None = None
    source: str = Field(default="MANUAL", max_length=32)
    created_by: str | None = Field(default=None, max_length=64)


class CaseVersionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_id: int
    version: int
    input_data: dict
    business_context: dict | None
    expected_behavior: dict | None
    expected_params: dict | None
    expected_facts: dict | None
    evaluation_specs: dict | None
    product_snapshot_id: int | None
    source: str
    approval_status: str
    approved_by: str | None
    approved_at: datetime | None
    created_by: str | None
    created_at: datetime


class CaseImportRequest(BaseModel):
    cases: list[dict] = Field(min_length=1, max_length=200)


class CaseImportResult(BaseModel):
    created: list[dict]
    skipped: list[dict]
    failed: list[dict]


class CaseVersionApprovalUpdate(BaseModel):
    approval_status: Literal["APPROVED", "REJECTED"]
    approved_by: str | None = Field(default=None, max_length=64)


class CandidateCaseCreate(BaseModel):
    case_code: str | None = Field(default=None, min_length=1, max_length=64)
    case_name: str | None = Field(default=None, min_length=1, max_length=128)
    category: str = Field(default="CONTENT_QUALITY", min_length=1, max_length=64)


class CandidateCaseRead(BaseModel):
    case: CaseRead
    case_version: CaseVersionRead
