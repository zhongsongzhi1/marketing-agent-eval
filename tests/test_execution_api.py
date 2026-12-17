import asyncio
import hashlib
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.runner import (
    AgentRunResult,
    StaticAgentRunner,
    get_agent_runner,
)
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import EvalCase, EvalCaseVersion
from app.services import dataset_service, task_service

EVALUATION_SPECS = {
    "product_accuracy": {
        "enabled": True,
        "checks": ["interest_rate", "max_amount"],
        "evaluator": "rule",
    },
    "marketing_compliance": {
        "enabled": True,
        "checks": ["forbidden_words"],
        "evaluator": "rule",
    },
    "sms_length": {"enabled": True, "evaluator": "rule", "config": {"max_chars": 70}},
}

EXPECTED_FACTS = {"interest_rate": "3.5%", "max_amount": 300000}

TASK_SQL = "select id from eval_task where task_code like 'EXE-TASK-%'"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


class BoomRunner:
    async def run(self, *, input_data: dict, product_data: dict, config: dict):
        raise RuntimeError("agent timeout")


async def _prepare_started_task(
    client: AsyncClient,
    case_count: int = 1,
    config_snapshot: dict | None = None,
) -> tuple[int, int]:
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"EXE-DS-{suffix}", dataset_name="执行链路数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        for index in range(case_count):
            case = EvalCase(
                case_code=f"EXE-CASE-{suffix}-{index}",
                case_name=f"执行链路用例 {index}",
                category="PRODUCT_ACCURACY",
            )
            session.add(case)
            await session.flush()
            case_version = EvalCaseVersion(
                case_id=case.id,
                version=1,
                input_data={
                    "channel": "SMS",
                    "product_code": "HOUSE_DECOR_001",
                    "index": index,
                },
                expected_facts=EXPECTED_FACTS,
                evaluation_specs=EVALUATION_SPECS,
            )
            session.add(case_version)
            await session.flush()
            await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()
        dataset_version_id = version.id

    resp = await client.post(
        "/tasks",
        json={
            "task_code": f"EXE-TASK-{suffix}",
            "task_name": "执行链路任务",
            "evaluation_mode": "REGRESSION",
            "dataset_version_ids": [dataset_version_id],
            "config_snapshot": config_snapshot
            or {"agent": {"version": "V2.0"}, "prompt": {"version": "P3"}},
            "evaluator_version": "E1",
        },
    )
    assert resp.status_code == 201
    task_id = resp.json()["id"]

    resp = await client.post(f"/tasks/{task_id}/start")
    assert resp.status_code == 200

    resp = await client.get(f"/tasks/{task_id}/runs")
    return task_id, resp.json()[0]["id"]


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    async with AsyncSessionLocal() as session:
        task_ids = f"select id from eval_task where task_code like 'EXE-TASK-%'"
        case_run_ids = f"select id from eval_case_run where task_id in ({task_ids})"
        await session.execute(
            text(f"delete from eval_result where case_run_id in ({case_run_ids})")
        )
        await session.execute(
            text(f"delete from agent_run where case_run_id in ({case_run_ids})")
        )
        await session.execute(text(f"delete from eval_task where id in ({task_ids})"))
        await session.execute(text("delete from eval_dataset where dataset_code like 'EXE-DS-%'"))
        await session.execute(text("delete from eval_case where case_code like 'EXE-CASE-%'"))
        await session.commit()


async def test_execute_passes_and_aggregates(client):
    task_id, case_run_id = await _prepare_started_task(client)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000 申请便捷"}
    )

    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    assert resp.status_code == 200
    payload = resp.json()

    assert payload["case_run"]["run_status"] == "SUCCESS"
    assert payload["agent_run"]["status"] == "SUCCESS"
    assert payload["agent_run"]["case_run_id"] == case_run_id
    assert payload["agent_run"]["run_mode"] == "EVALUATION"

    metrics = {item["metric_name"]: item["status"] for item in payload["results"]}
    assert metrics == {
        "product_accuracy": "PASS",
        "marketing_compliance": "PASS",
        "sms_length": "PASS",
    }

    resp = await client.get(f"/tasks/{task_id}/runs/{case_run_id}/results")
    assert len(resp.json()) == 3

    resp = await client.post(f"/tasks/{task_id}/complete")
    task = resp.json()
    assert task["status"] == "SUCCESS"
    assert task["passed_cases"] == 1
    assert task["gate_status"] == "PASSED"


async def test_execute_captures_prompt_snapshot(client):
    prompt = "你是装修贷营销文案助手，请严格遵循合规要求。"
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    task_id, case_run_id = await _prepare_started_task(
        client,
        config_snapshot={
            "agent": {"version": "V2.0"},
            "prompt": {"version": "P3", "content": prompt, "hash": digest},
        },
    )
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000 申请便捷"}
    )

    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    assert resp.status_code == 200
    run = resp.json()["agent_run"]
    assert run["prompt_content"] == prompt
    assert run["prompt_hash"] == digest

    # 仅声明版本、没有内容的旧配置保持兼容，快照为空
    legacy_task_id, legacy_case_run_id = await _prepare_started_task(client)
    resp = await client.post(
        f"/tasks/{legacy_task_id}/runs/{legacy_case_run_id}/execute"
    )
    legacy_run = resp.json()["agent_run"]
    assert legacy_run["prompt_content"] is None
    assert legacy_run["prompt_hash"] is None


async def test_task_rejects_prompt_hash_mismatch() -> None:
    async with AsyncSessionLocal() as session:
        try:
            await task_service.create_task(
                session,
                task_code=f"EXE-TASK-{_suffix()}",
                task_name="非法快照任务",
                evaluation_mode="REGRESSION",
                dataset_version_ids=[],
                config_snapshot={"prompt": {"content": "hello", "hash": "not-a-hash"}},
            )
            raise AssertionError("prompt hash mismatch must be rejected")
        except task_service.InvalidConfigSnapshotError as exc:
            assert "does not match" in str(exc)
        finally:
            await session.rollback()


async def test_execute_detects_compliance_violation(client):
    task_id, case_run_id = await _prepare_started_task(client)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000 保证审批通过"}
    )

    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    payload = resp.json()
    results = {item["metric_name"]: item for item in payload["results"]}

    assert results["product_accuracy"]["status"] == "PASS"
    assert results["marketing_compliance"]["status"] == "FAIL"
    assert results["marketing_compliance"]["details"]["risk_level"] == "HIGH"
    assert "保证审批通过" in results["marketing_compliance"]["details"]["matched_content"]

    resp = await client.post(f"/tasks/{task_id}/complete")
    assert resp.json()["gate_status"] == "BLOCKED"


async def test_execute_records_agent_failure(client):
    task_id, case_run_id = await _prepare_started_task(client)
    app.dependency_overrides[get_agent_runner] = lambda: BoomRunner()

    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["case_run"]["run_status"] == "FAILED"
    assert payload["case_run"]["error_code"] == "AGENT_EXECUTION_ERROR"
    assert payload["agent_run"]["status"] == "FAILED"
    assert payload["agent_run"]["error_message"] == "agent timeout"
    assert payload["results"] == []

    resp = await client.post(f"/tasks/{task_id}/complete")
    task = resp.json()
    assert task["status"] == "FAILED"
    assert task["failed_cases"] == 1


async def test_execute_requires_running_task(client):
    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"EXE-DS-{suffix}", dataset_name="未启动任务数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        case = EvalCase(
            case_code=f"EXE-CASE-{suffix}", case_name="未启动用例", category="CONTENT_QUALITY"
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id, version=1, input_data={"channel": "SMS"}
        )
        session.add(case_version)
        await session.flush()
        await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()
        dataset_version_id = version.id

    resp = await client.post(
        "/tasks",
        json={
            "task_code": f"EXE-TASK-{suffix}",
            "task_name": "未启动任务",
            "evaluation_mode": "OFFLINE",
            "dataset_version_ids": [dataset_version_id],
            "config_snapshot": {"agent": {"version": "V2.0"}},
        },
    )
    task_id = resp.json()["id"]
    resp = await client.get(f"/tasks/{task_id}/runs")
    case_run_id = resp.json()[0]["id"]

    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    assert resp.status_code == 409
    assert "only RUNNING can execute" in resp.json()["detail"]

    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 409


async def test_execute_twice_conflicts(client):
    task_id, case_run_id = await _prepare_started_task(client)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000"}
    )

    assert (
        await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    ).status_code == 200
    resp = await client.post(f"/tasks/{task_id}/runs/{case_run_id}/execute")
    assert resp.status_code == 409

    resp = await client.post(f"/tasks/{task_id}/runs/99999999/execute")
    assert resp.status_code == 404


class ScenarioRunner:
    """按用例 input_data 返回不同文案，用于批量执行的混合场景。"""

    async def run(self, *, input_data: dict, product_data: dict, config: dict):
        if input_data.get("index") == 1:
            return AgentRunResult(
                output_data={"draft": "家装贷款 利率3.5% 额度300000 保证审批通过"}
            )
        return AgentRunResult(output_data={"draft": "家装贷款 利率3.5% 额度300000"})


async def _wait_task_done(client: AsyncClient, task_id: int, timeout: float = 10.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        resp = await client.get(f"/tasks/{task_id}")
        body = resp.json()
        if body["status"] != "RUNNING":
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} still RUNNING after {timeout}s")


async def test_batch_execute_runs_all_pending_and_aggregates(client):
    task_id, _ = await _prepare_started_task(client, case_count=3)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000 申请便捷"}
    )

    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 202
    accepted = resp.json()
    assert accepted["dispatched_cases"] == 3
    assert accepted["skipped_cases"] == 0
    assert accepted["task_status"] == "RUNNING"

    task = await _wait_task_done(client, task_id)
    assert task["status"] == "SUCCESS"
    assert task["total_cases"] == 3
    assert task["success_cases"] == 3
    assert task["passed_cases"] == 3
    assert task["gate_status"] == "PASSED"
    assert task["started_at"] is not None
    assert task["completed_at"] is not None

    resp = await client.get(f"/tasks/{task_id}/runs?run_status=PENDING")
    assert resp.json() == []

    resp = await client.get("/queue/stats")
    assert resp.status_code == 200
    stats = resp.json()
    assert stats["workers"]["workers"] >= 1
    assert stats["workers"]["processed"] >= 3
    assert stats["db"]["pending"] == 0

    # 任务已终态，不能再次批量执行
    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 409


async def test_expired_lease_is_reclaimed_by_another_worker(client):
    """模拟 Worker 崩溃：租约过期的 RUNNING 会被队列重新领取并留下重试痕迹。"""

    task_id, case_run_id = await _prepare_started_task(client)
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "update eval_case_run set run_status = 'RUNNING',"
                " locked_by = 'dead-worker',"
                " lease_expires_at = now() - interval '1 minute'"
                " where id = :i"
            ),
            {"i": case_run_id},
        )
        await session.commit()

    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "家装贷款 利率3.5% 额度300000"}
    )

    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 202
    assert resp.json()["dispatched_cases"] == 1

    task = await _wait_task_done(client, task_id)
    assert task["status"] == "SUCCESS"
    assert task["passed_cases"] == 1

    async with AsyncSessionLocal() as session:
        row = (
            await session.execute(
                text("select run_status, retry_count from eval_case_run where id = :i"),
                {"i": case_run_id},
            )
        ).one()
    assert row.run_status == "SUCCESS"
    assert row.retry_count == 1

    resp = await client.get("/queue/stats")
    assert resp.json()["workers"]["recovered"] >= 1
    assert resp.json()["db"]["expired_leases"] == 0


async def test_batch_execute_blocks_gate_on_single_violation(client):
    task_id, _ = await _prepare_started_task(client, case_count=3)
    app.dependency_overrides[get_agent_runner] = lambda: ScenarioRunner()

    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 202

    task = await _wait_task_done(client, task_id)
    assert task["passed_cases"] == 2
    assert task["gate_status"] == "BLOCKED"

    resp = await client.get(f"/tasks/{task_id}/runs?run_status=SUCCESS")
    runs = resp.json()
    assert len(runs) == 3
    failing_run = next(run for run in runs if run["input_data"]["index"] == 1)
    resp = await client.get(f"/tasks/{task_id}/runs/{failing_run['id']}/results")
    metrics = {item["metric_name"]: item["status"] for item in resp.json()}
    assert metrics["marketing_compliance"] == "FAIL"
