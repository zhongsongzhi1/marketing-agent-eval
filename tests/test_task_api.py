import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import EvalCase, EvalCaseVersion, EvalResult
from app.services import dataset_service


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _create_published_dataset_version(case_count: int, published: bool = True) -> int:
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"API-TD-{suffix}", dataset_name="任务测试数据集"
        )
        version = await dataset_service.create_version(
            session, dataset.id, version="V1"
        )
        for index in range(case_count):
            case = EvalCase(
                case_code=f"API-TC-{suffix}-{index}",
                case_name=f"任务测试用例 {index}",
                category="PRODUCT_ACCURACY",
            )
            session.add(case)
            await session.flush()
            case_version = EvalCaseVersion(
                case_id=case.id,
                version=1,
                input_data={"channel": "SMS", "index": index},
            )
            session.add(case_version)
            await session.flush()
            await dataset_service.add_case(session, version.id, case_version.id)
        if published:
            await dataset_service.publish(session, version.id)
        await session.commit()
        return version.id


def _task_payload(suffix: str, dataset_version_id: int) -> dict:
    return {
        "task_code": f"API-TASK-{suffix}",
        "task_name": "接口任务自检",
        "evaluation_mode": "REGRESSION",
        "dataset_version_ids": [dataset_version_id],
        "config_snapshot": {
            "agent": {"version": "V2.0", "workflow_commit": "a8f3c21"},
            "prompt": {"version": "P3", "hash": "sha256:demo"},
            "model": {"provider": "deepseek", "name": "deepseek-v4"},
            "rule": {"version": "R2", "hash": "sha256:demo"},
            "evaluator": {"version": "E1", "hash": "sha256:demo"},
        },
    }


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_result where case_run_id in ("
                " select id from eval_case_run where task_id in ("
                "  select id from eval_task where task_code like 'API-TASK-%'))"
            )
        )
        await session.execute(text("delete from eval_task where task_code like 'API-TASK-%'"))
        await session.execute(text("delete from eval_dataset where dataset_code like 'API-TD-%'"))
        await session.execute(text("delete from eval_case where case_code like 'API-TC-%'"))
        await session.commit()


async def test_create_task_generates_case_runs(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=2)

    resp = await client.post("/tasks", json=_task_payload(suffix, version_id))
    assert resp.status_code == 201
    task = resp.json()
    assert task["status"] == "PENDING"
    assert task["total_cases"] == 2
    assert task["config_snapshot"]["prompt"]["version"] == "P3"
    task_id = task["id"]

    resp = await client.get(f"/tasks/{task_id}/datasets")
    assert resp.status_code == 200
    datasets = resp.json()
    assert len(datasets) == 1
    assert datasets[0]["case_count"] == 2

    resp = await client.get(f"/tasks/{task_id}/runs")
    runs = resp.json()
    assert len(runs) == 2
    assert all(run["run_status"] == "PENDING" for run in runs)
    assert all(run["attempt_no"] == 1 for run in runs)
    assert {run["input_data"]["index"] for run in runs} == {0, 1}


async def test_create_task_rejects_draft_dataset_version(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=1, published=False)

    resp = await client.post("/tasks", json=_task_payload(suffix, version_id))
    assert resp.status_code == 409
    assert "only PUBLISHED is evaluable" in resp.json()["detail"]


async def test_task_state_machine(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=1)
    resp = await client.post("/tasks", json=_task_payload(suffix, version_id))
    task_id = resp.json()["id"]

    resp = await client.post(f"/tasks/{task_id}/start")
    assert resp.status_code == 200
    assert resp.json()["status"] == "RUNNING"
    assert resp.json()["started_at"] is not None

    resp = await client.post(f"/tasks/{task_id}/start")
    assert resp.status_code == 409

    resp = await client.post(f"/tasks/{task_id}/complete")
    assert resp.status_code == 200
    completed = resp.json()
    assert completed["status"] == "SUCCESS"
    assert completed["total_cases"] == 1
    assert completed["passed_cases"] == 0
    assert completed["gate_status"] is None
    assert completed["completed_at"] is not None

    resp = await client.post(f"/tasks/{task_id}/complete")
    assert resp.status_code == 409


async def test_complete_aggregates_results_and_gate(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=1)
    resp = await client.post("/tasks", json=_task_payload(suffix, version_id))
    task_id = resp.json()["id"]
    await client.post(f"/tasks/{task_id}/start")

    resp = await client.get(f"/tasks/{task_id}/runs")
    case_run_id = resp.json()[0]["id"]

    async with AsyncSessionLocal() as session:
        await session.execute(
            text("update eval_case_run set run_status = 'SUCCESS' where id = :i"),
            {"i": case_run_id},
        )
        session.add(
            EvalResult(
                case_run_id=case_run_id,
                evaluator_name="rule_evaluator",
                evaluator_type="RULE",
                metric_name="product_accuracy",
                status="PASS",
                score=None,
                evaluator_version="E1",
            )
        )
        await session.commit()

    resp = await client.post(f"/tasks/{task_id}/complete")
    task = resp.json()
    assert task["status"] == "SUCCESS"
    assert task["success_cases"] == 1
    assert task["failed_cases"] == 0
    assert task["passed_cases"] == 1
    assert task["gate_status"] == "PASSED"


async def test_gate_blocked_when_any_result_fails(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=1)
    resp = await client.post("/tasks", json=_task_payload(suffix, version_id))
    task_id = resp.json()["id"]
    await client.post(f"/tasks/{task_id}/start")

    resp = await client.get(f"/tasks/{task_id}/runs")
    case_run_id = resp.json()[0]["id"]

    async with AsyncSessionLocal() as session:
        await session.execute(
            text("update eval_case_run set run_status = 'SUCCESS' where id = :i"),
            {"i": case_run_id},
        )
        session.add_all(
            [
                EvalResult(
                    case_run_id=case_run_id,
                    evaluator_name="rule_evaluator",
                    evaluator_type="RULE",
                    metric_name="product_accuracy",
                    status="PASS",
                    evaluator_version="E1",
                ),
                EvalResult(
                    case_run_id=case_run_id,
                    evaluator_name="compliance_evaluator",
                    evaluator_type="RULE",
                    metric_name="marketing_compliance",
                    status="FAIL",
                    evaluator_version="E1",
                ),
            ]
        )
        await session.commit()

    resp = await client.post(f"/tasks/{task_id}/complete")
    task = resp.json()
    assert task["passed_cases"] == 0
    assert task["gate_status"] == "BLOCKED"


async def test_duplicate_task_code_and_validation(client):
    suffix = _suffix()
    version_id = await _create_published_dataset_version(case_count=1)
    payload = _task_payload(suffix, version_id)
    assert (await client.post("/tasks", json=payload)).status_code == 201

    resp = await client.post("/tasks", json=payload)
    assert resp.status_code == 409

    # config_snapshot 不能为空对象
    bad = dict(payload, task_code=f"API-TASK-{suffix}-X", config_snapshot={})
    resp = await client.post("/tasks", json=bad)
    assert resp.status_code == 422

    resp = await client.get("/tasks/99999999")
    assert resp.status_code == 404
