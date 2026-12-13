import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import EvalCase, EvalCaseTag, EvalCaseVersion
from app.services import dataset_service


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _create_published_version(published: bool = True) -> int:
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"CHG-DS-{suffix}", dataset_name="变更回归数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        case = EvalCase(
            case_code=f"CHG-CASE-{suffix}",
            case_name="变更回归用例",
            category="CONTENT_QUALITY",
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id, version=1, input_data={"channel": "SMS"}
        )
        session.add(case_version)
        await session.flush()
        await dataset_service.add_case(session, version.id, case_version.id)
        if published:
            await dataset_service.publish(session, version.id)
        await session.commit()
        return version.id


async def _create_tagged_case(tags: list[str]) -> int:
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        case = EvalCase(
            case_code=f"CHG-CASE-{suffix}",
            case_name=f"标签用例 {suffix}",
            category="CONTENT_QUALITY",
        )
        session.add(case)
        await session.flush()
        for tag in tags:
            session.add(EvalCaseTag(case_id=case.id, tag=tag))
        await session.commit()
        return case.id


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("delete from agent_change_record where change_code like 'TEST-CHG-%'")
        )
        await session.execute(
            text("delete from eval_task where task_code like 'REG-TEST-CHG-%'")
        )
        await session.execute(
            text("delete from eval_task where task_code like 'CHG-LINK-%'")
        )
        await session.execute(text("delete from eval_dataset where dataset_code like 'CHG-DS-%'"))
        await session.execute(text("delete from eval_case where case_code like 'CHG-CASE-%'"))
        await session.commit()


async def test_change_impact_analysis_by_tags(client):
    golden_case = await _create_tagged_case(["golden"])
    both_case = await _create_tagged_case(["golden", "sms"])
    await _create_tagged_case(["unrelated"])

    resp = await client.post(
        "/changes",
        json={
            "change_code": f"TEST-CHG-{_suffix()}",
            "change_type": "UPDATE",
            "object_type": "PROMPT",
            "old_version": "P2",
            "new_version": "P3",
            "affected_tags": ["golden", "sms"],
            "commit_id": "a8f3c21",
        },
    )
    assert resp.status_code == 201
    change = resp.json()
    assert change["affected_tags"] == ["golden", "sms"]

    resp = await client.get(f"/changes/{change['id']}/impacted-cases")
    cases = resp.json()
    impacted_ids = {item["case_id"] for item in cases}
    assert impacted_ids == {golden_case, both_case}
    matched = next(item for item in cases if item["case_id"] == both_case)
    assert sorted(matched["matched_tags"]) == ["golden", "sms"]

    resp = await client.get("/changes?object_type=PROMPT")
    assert any(item["id"] == change["id"] for item in resp.json())

    resp = await client.post(
        "/changes",
        json={
            "change_code": change["change_code"],
            "change_type": "UPDATE",
            "object_type": "MODEL",
        },
    )
    assert resp.status_code == 409

    resp = await client.get("/changes/99999999")
    assert resp.status_code == 404


async def test_trigger_regression_task(client):
    version_id = await _create_published_version()
    resp = await client.post(
        "/changes",
        json={
            "change_code": f"TEST-CHG-{_suffix()}",
            "change_type": "UPDATE",
            "object_type": "PROMPT",
            "old_version": "P2",
            "new_version": "P3",
            "affected_tags": ["golden"],
            "commit_id": "a8f3c21",
        },
    )
    change = resp.json()

    resp = await client.post(
        f"/changes/{change['id']}/regression",
        json={"dataset_version_ids": [version_id]},
    )
    assert resp.status_code == 201
    task = resp.json()
    assert task["evaluation_mode"] == "REGRESSION"
    assert task["task_code"].startswith("REG-")
    assert task["prompt_version"] == "P3"
    assert task["config_snapshot"]["change"]["commit_id"] == "a8f3c21"
    assert task["total_cases"] == 1
    assert task["status"] == "PENDING"

    resp = await client.get(f"/changes/{change['id']}/tasks")
    links = resp.json()
    assert len(links) == 1
    assert links[0]["task_id"] == task["id"]
    assert links[0]["relation_type"] == "TRIGGERED"

    # 任务能正常启动并执行
    resp = await client.post(f"/tasks/{task['id']}/start")
    assert resp.status_code == 200


async def test_trigger_regression_rejects_draft_version(client):
    version_id = await _create_published_version(published=False)
    resp = await client.post(
        "/changes",
        json={
            "change_code": f"TEST-CHG-{_suffix()}",
            "change_type": "UPDATE",
            "object_type": "MODEL",
            "new_version": "M2",
        },
    )
    change = resp.json()

    resp = await client.post(
        f"/changes/{change['id']}/regression",
        json={"dataset_version_ids": [version_id]},
    )
    assert resp.status_code == 409
    assert "only PUBLISHED is evaluable" in resp.json()["detail"]


async def test_manual_task_link(client):
    version_id = await _create_published_version()
    suffix = _suffix()
    resp = await client.post(
        "/tasks",
        json={
            "task_code": f"CHG-LINK-{suffix}",
            "task_name": "手工回归任务",
            "evaluation_mode": "REGRESSION",
            "dataset_version_ids": [version_id],
            "config_snapshot": {"agent": {"version": "V2.0"}},
        },
    )
    assert resp.status_code == 201
    task_id = resp.json()["id"]

    resp = await client.post(
        "/changes",
        json={
            "change_code": f"TEST-CHG-{_suffix()}",
            "change_type": "ROLLBACK",
            "object_type": "AGENT_WORKFLOW",
            "new_version": "V1.9",
        },
    )
    change_id = resp.json()["id"]

    resp = await client.post(
        f"/changes/{change_id}/tasks", json={"task_id": task_id}
    )
    assert resp.status_code == 201
    assert resp.json()["relation_type"] == "MANUAL"

    resp = await client.post(
        f"/changes/{change_id}/tasks", json={"task_id": task_id}
    )
    assert resp.status_code == 409

    resp = await client.post("/changes/99999999/tasks", json={"task_id": task_id})
    assert resp.status_code == 404

    resp = await client.get(f"/changes/{change_id}/impacted-cases")
    assert resp.json() == []
