"""数据集与数据集版本的服务层规则：草稿可改，发布后冻结。"""

import hashlib
from datetime import datetime, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    EvalCaseVersion,
    EvalDataset,
    EvalDatasetVersion,
    EvalDatasetVersionCase,
)

STATUS_DRAFT = "DRAFT"
STATUS_PUBLISHED = "PUBLISHED"
STATUS_ARCHIVED = "ARCHIVED"


class DatasetServiceError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class DatasetNotFoundError(DatasetServiceError):
    pass


class VersionNotDraftError(DatasetServiceError):
    pass


class EmptyVersionError(DatasetServiceError):
    pass


class CaseVersionNotApprovedError(DatasetServiceError):
    pass


# ---------------------------------------------------------------- 数据集


async def create_dataset(
    session: AsyncSession,
    *,
    dataset_code: str,
    dataset_name: str,
    description: str | None = None,
    dataset_type: str = "GENERAL",
    created_by: str | None = None,
) -> EvalDataset:
    dataset = EvalDataset(
        dataset_code=dataset_code,
        dataset_name=dataset_name,
        description=description,
        dataset_type=dataset_type,
        created_by=created_by,
    )
    session.add(dataset)
    await session.flush()
    return dataset


async def get_dataset(session: AsyncSession, dataset_id: int) -> EvalDataset:
    dataset = await session.get(EvalDataset, dataset_id)
    if dataset is None:
        raise DatasetNotFoundError(f"dataset {dataset_id} not found")
    return dataset


async def list_datasets(
    session: AsyncSession, *, limit: int = 20, offset: int = 0
) -> list[EvalDataset]:
    result = await session.execute(
        select(EvalDataset).order_by(EvalDataset.id).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def update_dataset(
    session: AsyncSession,
    dataset_id: int,
    *,
    dataset_name: str | None = None,
    description: str | None = None,
    status: str | None = None,
) -> EvalDataset:
    dataset = await get_dataset(session, dataset_id)
    if dataset_name is not None:
        dataset.dataset_name = dataset_name
    if description is not None:
        dataset.description = description
    if status is not None:
        dataset.status = status
    await session.flush()
    return dataset


# ---------------------------------------------------------------- 数据集版本


async def create_version(
    session: AsyncSession,
    dataset_id: int,
    *,
    version: str,
    description: str | None = None,
    created_by: str | None = None,
) -> EvalDatasetVersion:
    await get_dataset(session, dataset_id)
    dataset_version = EvalDatasetVersion(
        dataset_id=dataset_id,
        version=version,
        description=description,
        created_by=created_by,
    )
    session.add(dataset_version)
    await session.flush()
    return dataset_version


async def get_version(
    session: AsyncSession, dataset_id: int, dataset_version_id: int
) -> EvalDatasetVersion:
    version = await session.get(EvalDatasetVersion, dataset_version_id)
    if version is None or version.dataset_id != dataset_id:
        raise DatasetNotFoundError(
            f"dataset version {dataset_version_id} not found in dataset {dataset_id}"
        )
    return version


async def list_versions(
    session: AsyncSession, dataset_id: int, *, limit: int = 50, offset: int = 0
) -> list[EvalDatasetVersion]:
    await get_dataset(session, dataset_id)
    result = await session.execute(
        select(EvalDatasetVersion)
        .where(EvalDatasetVersion.dataset_id == dataset_id)
        .order_by(EvalDatasetVersion.id)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


def _ensure_draft(version: EvalDatasetVersion) -> None:
    if version.status != STATUS_DRAFT:
        raise VersionNotDraftError(
            f"dataset version {version.id} is {version.status}, only DRAFT is writable"
        )


async def compute_content_hash(session: AsyncSession, dataset_version_id: int) -> str:
    """按 sequence 顺序对 (case_version_id, sequence) 生成稳定指纹。"""

    rows = (
        await session.execute(
            select(
                EvalDatasetVersionCase.case_version_id,
                EvalDatasetVersionCase.sequence,
            )
            .where(EvalDatasetVersionCase.dataset_version_id == dataset_version_id)
            .order_by(
                EvalDatasetVersionCase.sequence,
                EvalDatasetVersionCase.case_version_id,
            )
        )
    ).all()

    canonical = "\n".join(f"{row.case_version_id}:{row.sequence}" for row in rows)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def add_case(
    session: AsyncSession,
    dataset_version_id: int,
    case_version_id: int,
    sequence: int | None = None,
) -> EvalDatasetVersionCase:
    """向草稿版本追加一个用例版本，sequence 省略时追加到末尾。"""

    version = await session.get(EvalDatasetVersion, dataset_version_id)
    if version is None:
        raise DatasetNotFoundError(f"dataset version {dataset_version_id} not found")
    _ensure_draft(version)

    approval_status = await session.scalar(
        select(EvalCaseVersion.approval_status).where(
            EvalCaseVersion.id == case_version_id
        )
    )
    if approval_status is None:
        raise DatasetServiceError(f"case version {case_version_id} not found")
    if approval_status != "APPROVED":
        raise CaseVersionNotApprovedError(
            f"case version {case_version_id} is {approval_status}, only APPROVED is allowed"
        )

    if sequence is None:
        max_sequence = await session.scalar(
            select(func.max(EvalDatasetVersionCase.sequence)).where(
                EvalDatasetVersionCase.dataset_version_id == dataset_version_id
            )
        )
        sequence = 0 if max_sequence is None else max_sequence + 1

    link = EvalDatasetVersionCase(
        dataset_version_id=dataset_version_id,
        case_version_id=case_version_id,
        sequence=sequence,
    )
    session.add(link)
    await session.flush()
    return link


async def remove_case(
    session: AsyncSession, dataset_version_id: int, case_version_id: int
) -> None:
    """从草稿版本移除一个用例版本。"""

    version = await session.get(EvalDatasetVersion, dataset_version_id)
    if version is None:
        raise DatasetNotFoundError(f"dataset version {dataset_version_id} not found")
    _ensure_draft(version)

    await session.execute(
        delete(EvalDatasetVersionCase).where(
            EvalDatasetVersionCase.dataset_version_id == dataset_version_id,
            EvalDatasetVersionCase.case_version_id == case_version_id,
        )
    )


async def publish(
    session: AsyncSession,
    dataset_version_id: int,
    published_at: datetime | None = None,
) -> EvalDatasetVersion:
    """发布版本：冻结用例数量与内容指纹，之后该版本只读。"""

    version = await session.get(EvalDatasetVersion, dataset_version_id)
    if version is None:
        raise DatasetNotFoundError(f"dataset version {dataset_version_id} not found")
    _ensure_draft(version)

    case_count = await session.scalar(
        select(func.count())
        .select_from(EvalDatasetVersionCase)
        .where(EvalDatasetVersionCase.dataset_version_id == dataset_version_id)
    )
    if not case_count:
        raise EmptyVersionError("cannot publish an empty dataset version")

    version.case_count = case_count
    version.content_hash = await compute_content_hash(session, dataset_version_id)
    version.status = STATUS_PUBLISHED
    version.published_at = published_at or datetime.now(timezone.utc)
    await session.flush()
    return version


async def verify_content(session: AsyncSession, dataset_version_id: int) -> bool:
    """校验已冻结版本的用例组合是否与发布时一致。"""

    version = await session.get(EvalDatasetVersion, dataset_version_id)
    if version is None:
        raise DatasetNotFoundError(f"dataset version {dataset_version_id} not found")
    if version.content_hash is None:
        return False
    return version.content_hash == await compute_content_hash(session, dataset_version_id)
