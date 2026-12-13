import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import EvalCase, EvalCaseVersion


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        await session.execute(text("delete from eval_dataset where dataset_code like 'API-TEST-%'"))
        await session.execute(text("delete from eval_case where case_code like 'API-TEST-%'"))
        await session.commit()


async def _create_case_version(index: int) -> tuple[int, int]:
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        case = EvalCase(
            case_code=f"API-TEST-CASE-{suffix}-{index}",
            case_name=f"接口测试用例 {index}",
            category="PRODUCT_ACCURACY",
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id, version=1, input_data={"channel": "SMS"}
        )
        session.add(case_version)
        await session.commit()
        return case_version.id


async def test_dataset_lifecycle(client):
    suffix = _suffix()

    resp = await client.post(
        "/datasets",
        json={"dataset_code": f"API-TEST-{suffix}", "dataset_name": "接口自检集"},
    )
    assert resp.status_code == 201
    dataset = resp.json()
    assert dataset["status"] == "ACTIVE"
    dataset_id = dataset["id"]

    resp = await client.post(f"/datasets/{dataset_id}/versions", json={"version": "V1"})
    assert resp.status_code == 201
    version = resp.json()
    assert version["status"] == "DRAFT"
    assert version["case_count"] == 0
    version_id = version["id"]

    case_version_id = await _create_case_version(0)
    resp = await client.post(
        f"/datasets/{dataset_id}/versions/{version_id}/cases",
        json={"case_version_id": case_version_id},
    )
    assert resp.status_code == 201

    resp = await client.post(f"/datasets/{dataset_id}/versions/{version_id}/publish")
    assert resp.status_code == 200
    published = resp.json()
    assert published["status"] == "PUBLISHED"
    assert published["case_count"] == 1
    assert len(published["content_hash"]) == 64
    assert published["published_at"] is not None

    resp = await client.get(f"/datasets/{dataset_id}/versions/{version_id}/verify")
    assert resp.status_code == 200
    verified = resp.json()
    assert verified["consistent"] is True
    assert verified["computed_hash"] == verified["content_hash"]


async def test_published_version_rejects_new_case(client):
    suffix = _suffix()
    resp = await client.post(
        "/datasets", json={"dataset_code": f"API-TEST-{suffix}", "dataset_name": "冻结校验"}
    )
    dataset_id = resp.json()["id"]
    resp = await client.post(f"/datasets/{dataset_id}/versions", json={"version": "V1"})
    version_id = resp.json()["id"]

    first = await _create_case_version(1)
    resp = await client.post(
        f"/datasets/{dataset_id}/versions/{version_id}/cases",
        json={"case_version_id": first},
    )
    assert resp.status_code == 201
    resp = await client.post(f"/datasets/{dataset_id}/versions/{version_id}/publish")
    assert resp.status_code == 200

    second = await _create_case_version(2)
    resp = await client.post(
        f"/datasets/{dataset_id}/versions/{version_id}/cases",
        json={"case_version_id": second},
    )
    assert resp.status_code == 409
    assert "only DRAFT is writable" in resp.json()["detail"]


async def test_publish_empty_version_returns_400(client):
    suffix = _suffix()
    resp = await client.post(
        "/datasets", json={"dataset_code": f"API-TEST-{suffix}", "dataset_name": "空版本"}
    )
    dataset_id = resp.json()["id"]
    resp = await client.post(f"/datasets/{dataset_id}/versions", json={"version": "V1"})
    version_id = resp.json()["id"]

    resp = await client.post(f"/datasets/{dataset_id}/versions/{version_id}/publish")
    assert resp.status_code == 400


async def test_duplicate_dataset_code_returns_409(client):
    suffix = _suffix()
    payload = {"dataset_code": f"API-TEST-{suffix}", "dataset_name": "重复编码"}
    assert (await client.post("/datasets", json=payload)).status_code == 201
    resp = await client.post("/datasets", json=payload)
    assert resp.status_code == 409


async def test_unknown_dataset_returns_404(client):
    resp = await client.get("/datasets/99999999")
    assert resp.status_code == 404

    resp = await client.get("/datasets/99999999/versions/1")
    assert resp.status_code == 404
