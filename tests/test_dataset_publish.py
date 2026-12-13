import uuid

import pytest
from sqlalchemy import select, text

from app.core.database import AsyncSessionLocal
from app.models import EvalCase, EvalCaseVersion, EvalDataset, EvalDatasetVersion
from app.services import dataset_service


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _create_dataset_version(session, case_count: int = 2):
    suffix = _suffix()
    dataset = EvalDataset(dataset_code=f"TEST-DS-{suffix}", dataset_name="发布冻结测试集")
    session.add(dataset)
    await session.flush()

    version = EvalDatasetVersion(dataset_id=dataset.id, version="V1")
    session.add(version)
    await session.flush()

    case_versions = []
    for index in range(case_count):
        case = EvalCase(
            case_code=f"TEST-CASE-{suffix}-{index}",
            case_name=f"测试用例 {index}",
            category="PRODUCT_ACCURACY",
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id, version=1, input_data={"channel": "SMS", "index": index}
        )
        session.add(case_version)
        await session.flush()
        case_versions.append(case_version)
        await dataset_service.add_case(session, version.id, case_version.id)

    await session.commit()
    return dataset.id, version.id


@pytest.fixture
async def session():
    async with AsyncSessionLocal() as db_session:
        yield db_session
        await db_session.rollback()
        await db_session.execute(
            text("delete from eval_dataset where dataset_code like 'TEST-DS-%'")
        )
        await db_session.execute(
            text("delete from eval_case where case_code like 'TEST-CASE-%'")
        )
        await db_session.commit()


async def test_publish_freezes_case_count_and_hash(session):
    _, version_id = await _create_dataset_version(session, case_count=2)

    version = await dataset_service.publish(session, version_id)
    await session.commit()

    assert version.status == dataset_service.STATUS_PUBLISHED
    assert version.case_count == 2
    assert version.published_at is not None
    assert version.content_hash is not None
    assert len(version.content_hash) == 64
    assert await dataset_service.verify_content(session, version_id) is True


async def test_published_version_rejects_writes(session):
    _, version_id = await _create_dataset_version(session, case_count=1)
    await dataset_service.publish(session, version_id)
    await session.commit()

    case_version_id = await session.scalar(
        text("select case_version_id from eval_dataset_version_case where dataset_version_id = :i"),
        {"i": version_id},
    )

    with pytest.raises(ValueError, match="only DRAFT is writable"):
        await dataset_service.add_case(session, version_id, case_version_id)

    with pytest.raises(ValueError, match="only DRAFT is writable"):
        await dataset_service.remove_case(session, version_id, case_version_id)

    with pytest.raises(ValueError, match="only DRAFT is writable"):
        await dataset_service.publish(session, version_id)


async def test_publish_empty_version_rejected(session):
    dataset = EvalDataset(dataset_code=f"TEST-DS-{_suffix()}", dataset_name="空版本")
    session.add(dataset)
    await session.flush()
    version = EvalDatasetVersion(dataset_id=dataset.id, version="V1")
    session.add(version)
    await session.flush()

    with pytest.raises(ValueError, match="cannot publish an empty dataset version"):
        await dataset_service.publish(session, version.id)


async def test_hash_tracks_case_composition(session):
    _, version_id = await _create_dataset_version(session, case_count=1)
    first_hash = await dataset_service.compute_content_hash(session, version_id)

    case = EvalCase(
        case_code=f"TEST-CASE-{_suffix()}", case_name="追加用例", category="CONTENT_QUALITY"
    )
    session.add(case)
    await session.flush()
    case_version = EvalCaseVersion(case_id=case.id, version=1, input_data={"channel": "APP"})
    session.add(case_version)
    await session.flush()
    await dataset_service.add_case(session, version_id, case_version.id)

    second_hash = await dataset_service.compute_content_hash(session, version_id)
    assert first_hash != second_hash


async def test_verify_content_detects_tampering(session):
    _, version_id = await _create_dataset_version(session, case_count=1)
    await dataset_service.publish(session, version_id)
    await session.commit()

    # 绕过服务层直接改关联，模拟历史版本被篡改
    await session.execute(
        text(
            "update eval_dataset_version_case set sequence = sequence + 10"
            " where dataset_version_id = :i"
        ),
        {"i": version_id},
    )
    await session.commit()

    assert await dataset_service.verify_content(session, version_id) is False

    status = await session.scalar(
        select(EvalDatasetVersion.status).where(EvalDatasetVersion.id == version_id)
    )
    assert status == dataset_service.STATUS_PUBLISHED
