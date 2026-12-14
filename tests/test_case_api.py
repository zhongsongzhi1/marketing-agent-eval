import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        await session.execute(text("delete from eval_case where case_code like 'API-CASE-%'"))
        await session.commit()


async def _create_case(client: AsyncClient, suffix: str) -> dict:
    resp = await client.post(
        "/cases",
        json={
            "case_code": f"API-CASE-{suffix}",
            "case_name": "接口自检用例",
            "category": "PRODUCT_ACCURACY",
        },
    )
    assert resp.status_code == 201
    return resp.json()


async def test_case_lifecycle(client):
    suffix = _suffix()
    case = await _create_case(client, suffix)
    assert case["status"] == "ACTIVE"
    case_id = case["id"]

    resp = await client.post(f"/cases/{case_id}/versions", json={"input_data": {"channel": "SMS"}})
    assert resp.status_code == 201
    first = resp.json()
    assert first["version"] == 1
    assert first["approval_status"] == "APPROVED"
    assert first["source"] == "MANUAL"

    resp = await client.post(
        f"/cases/{case_id}/versions",
        json={
            "input_data": {"channel": "APP"},
            "expected_facts": {"interest_rate": "3.5%"},
            "evaluation_specs": {"product_accuracy": {"enabled": True}},
        },
    )
    assert resp.status_code == 201
    assert resp.json()["version"] == 2

    resp = await client.get(f"/cases/{case_id}/versions")
    assert [item["version"] for item in resp.json()] == [1, 2]

    resp = await client.get(f"/cases/{case_id}/versions/{first['id']}")
    assert resp.status_code == 200
    assert resp.json()["input_data"] == {"channel": "SMS"}

    resp = await client.get(f"/cases?category=PRODUCT_ACCURACY&limit=50")
    assert resp.status_code == 200
    assert any(item["id"] == case_id for item in resp.json())


async def test_case_tags(client):
    suffix = _suffix()
    case = await _create_case(client, suffix)
    case_id = case["id"]

    for tag in ("golden", "regression"):
        resp = await client.post(f"/cases/{case_id}/tags", json={"tag": tag})
        assert resp.status_code == 201

    resp = await client.get(f"/cases/{case_id}/tags")
    assert [item["tag"] for item in resp.json()] == ["golden", "regression"]

    resp = await client.post(f"/cases/{case_id}/tags", json={"tag": "golden"})
    assert resp.status_code == 409

    resp = await client.delete(f"/cases/{case_id}/tags/golden")
    assert resp.status_code == 204

    resp = await client.get(f"/cases/{case_id}/tags")
    assert [item["tag"] for item in resp.json()] == ["regression"]


async def test_duplicate_case_code_and_version(client):
    suffix = _suffix()
    case = await _create_case(client, suffix)

    resp = await client.post(
        "/cases",
        json={
            "case_code": f"API-CASE-{suffix}",
            "case_name": "重复编码",
            "category": "CONTENT_QUALITY",
        },
    )
    assert resp.status_code == 409

    resp = await client.post(
        f"/cases/{case['id']}/versions", json={"version": 1, "input_data": {"channel": "SMS"}}
    )
    assert resp.status_code == 201
    resp = await client.post(
        f"/cases/{case['id']}/versions", json={"version": 1, "input_data": {"channel": "APP"}}
    )
    assert resp.status_code == 409


async def test_unknown_case_returns_404(client):
    resp = await client.get("/cases/99999999")
    assert resp.status_code == 404
    resp = await client.get("/cases/99999999/versions")
    assert resp.status_code == 404


async def test_version_requires_input_data(client):
    suffix = _suffix()
    case = await _create_case(client, suffix)
    resp = await client.post(f"/cases/{case['id']}/versions", json={"expected_facts": {}})
    assert resp.status_code == 422
