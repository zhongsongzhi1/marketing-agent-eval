from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class DatasetCreate(BaseModel):
    dataset_code: str = Field(min_length=1, max_length=64)
    dataset_name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    dataset_type: str = Field(default="GENERAL", max_length=32)
    created_by: str | None = Field(default=None, max_length=64)


class DatasetUpdate(BaseModel):
    dataset_name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    status: str | None = Field(default=None, max_length=32)


class DatasetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    dataset_code: str
    dataset_name: str
    description: str | None
    dataset_type: str
    status: str
    created_by: str | None
    created_at: datetime
    updated_at: datetime


class DatasetVersionCreate(BaseModel):
    version: str = Field(min_length=1, max_length=32)
    description: str | None = None
    created_by: str | None = Field(default=None, max_length=64)


class DatasetVersionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    dataset_id: int
    version: str
    description: str | None
    status: str
    case_count: int
    content_hash: str | None
    created_by: str | None
    published_at: datetime | None
    created_at: datetime


class DatasetVersionCaseAdd(BaseModel):
    case_version_id: int
    sequence: int | None = Field(default=None, ge=0)


class DatasetVersionVerifyResult(BaseModel):
    dataset_version_id: int
    status: str
    case_count: int
    content_hash: str | None
    computed_hash: str
    consistent: bool
