from pydantic import BaseModel, Field


class DiagnoseRequest(BaseModel):
    use_llm: bool = True


class CandidateCause(BaseModel):
    cause: str
    confidence: float
    reason: str | None = None
    source: str | None = None


class DiagnosisRead(BaseModel):
    issue_id: int
    analysis_id: int
    analysis_method: str
    candidates: list[CandidateCause]
    confirmed_cause: str | None
    required_manual_review: bool
    evidence_count: int


class RegressionCaseRequest(BaseModel):
    case_code: str | None = Field(default=None, min_length=1, max_length=64)
    tags: list[str] | None = None


class RegressionCaseRead(BaseModel):
    issue_id: int
    case_id: int
    case_code: str
    case_name: str
    category: str
    case_version_id: int
    version: int
    tags: list[str]
