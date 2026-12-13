from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class IssueCreate(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    business_issue_type: str = Field(min_length=1, max_length=64)
    severity: str = Field(pattern="^(LOW|MEDIUM|HIGH|CRITICAL)$")
    description: str | None = None
    issue_code: str | None = Field(default=None, max_length=64)
    source_type: str | None = Field(default=None, max_length=32)
    source_run_id: int | None = None
    source_case_run_id: int | None = None
    source_eval_result_id: int | None = None
    assignee: str | None = Field(default=None, max_length=64)


class IssueUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=256)
    severity: str | None = Field(default=None, pattern="^(LOW|MEDIUM|HIGH|CRITICAL)$")
    status: str | None = Field(
        default=None,
        pattern="^(PENDING|ANALYZING|ROOT_CAUSE_CONFIRMED|FIXING|FIXED|REGRESSION_TESTING|VERIFIED|CLOSED)$",
    )
    description: str | None = None
    assignee: str | None = Field(default=None, max_length=64)
    confirmed_root_cause: str | None = Field(default=None, max_length=64)


class IssueRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_code: str
    title: str
    business_issue_type: str
    severity: str
    status: str
    description: str | None
    source_type: str | None
    source_run_id: int | None
    source_case_run_id: int | None
    source_eval_result_id: int | None
    confirmed_root_cause: str | None
    assignee: str | None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    closed_at: datetime | None


class IssueEvidenceCreate(BaseModel):
    evidence_type: str = Field(min_length=1, max_length=64)
    evidence_source: str | None = Field(default=None, max_length=64)
    trace_id: str | None = Field(default=None, max_length=128)
    event_id: int | None = None
    expected_value: dict | None = None
    actual_value: dict | None = None
    evidence_content: dict | None = None


class IssueEvidenceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_id: int
    evidence_type: str
    evidence_source: str | None
    trace_id: str | None
    event_id: int | None
    expected_value: dict | None
    actual_value: dict | None
    evidence_content: dict | None
    created_at: datetime


class IssueAnalysisCreate(BaseModel):
    analysis_summary: str = Field(min_length=1)
    candidate_causes: list[dict] | None = None
    analysis_method: str = Field(default="MANUAL", pattern="^(RULE|LLM|HYBRID|MANUAL)$")
    confidence: Decimal | None = Field(default=None, ge=0, le=1)
    confirmed_cause: str | None = Field(default=None, max_length=64)
    reviewer: str | None = Field(default=None, max_length=64)


class IssueAnalysisRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_id: int
    analysis_method: str
    candidate_causes: dict | None
    confidence: Decimal | None
    confirmed_cause: str | None
    analysis_summary: str | None
    reviewer: str | None
    reviewed_at: datetime | None
    created_at: datetime


class IssueCaseLinkCreate(BaseModel):
    case_id: int
    relation_type: str = Field(pattern="^(ROOT_CASE|REGRESSION_CASE|RELATED_CASE)$")
    case_version_id: int | None = None


class IssueCaseLinkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_id: int
    case_id: int
    case_version_id: int | None
    relation_type: str
    created_at: datetime
