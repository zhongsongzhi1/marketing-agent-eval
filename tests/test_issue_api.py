import asyncio
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.runner import StaticAgentRunner, get_agent_runner
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentRun, EvalCase, EvalCaseVersion, EvalIssue
from app.services import dataset_service

SPECS = {
    "product_accuracy": {
        "enabled": True,
        "checks": ["interest_rate"],
        "evaluator": "rule",
    },
    "marketing_compliance": {
        "enabled": True,
        "checks": ["forbidden_words"],
        "evaluator": "rule",
    },
}

TASK_FILTER = "select id from eval_task where task_code like 'ISS-TASK-%'"


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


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


async def _prepare_failed_result(client: AsyncClient) -> dict:
    """跑一次同时命中 PASS 与 FAIL 的执行，返回可用于提问题的数据。"""

    suffix = _suffix()
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"ISS-DS-{suffix}", dataset_name="问题管理数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        case = EvalCase(
            case_code=f"ISS-CASE-{suffix}",
            case_name="问题管理用例",
            category="MARKETING_COMPLIANCE",
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id,
            version=1,
            input_data={"channel": "SMS"},
            expected_facts={"interest_rate": "3.5%"},
            evaluation_specs=SPECS,
        )
        session.add(case_version)
        await session.flush()
        await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()
        dataset_version_id = version.id
        case_id = case.id

    resp = await client.post(
        "/tasks",
        json={
            "task_code": f"ISS-TASK-{suffix}",
            "task_name": "问题管理任务",
            "evaluation_mode": "REGRESSION",
            "dataset_version_ids": [dataset_version_id],
            "config_snapshot": {"agent": {"version": "V2.0"}},
            "evaluator_version": "E1",
        },
    )
    task_id = resp.json()["id"]
    await client.post(f"/tasks/{task_id}/start")

    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner(
        {"draft": "利率3.5% 保证审批通过"}
    )
    resp = await client.post(f"/tasks/{task_id}/execute")
    assert resp.status_code == 202
    await _wait_task_done(client, task_id)

    resp = await client.get(f"/tasks/{task_id}/runs")
    case_run_id = resp.json()[0]["id"]
    resp = await client.get(f"/tasks/{task_id}/runs/{case_run_id}/results")
    results = resp.json()
    return {
        "task_id": task_id,
        "case_run_id": case_run_id,
        "case_id": case_id,
        "fail_result_id": next(item["id"] for item in results if item["status"] == "FAIL"),
        "pass_result_id": next(item["id"] for item in results if item["status"] == "PASS"),
    }


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    async with AsyncSessionLocal() as session:
        case_run_ids = f"select id from eval_case_run where task_id in ({TASK_FILTER})"
        await session.execute(
            text(
                "delete from eval_issue where source_case_run_id in"
                f" ({case_run_ids}) or issue_code like 'TEST-ISSUE-%'"
            )
        )
        await session.execute(
            text(f"delete from eval_result where case_run_id in ({case_run_ids})")
        )
        await session.execute(
            text(f"delete from agent_run where case_run_id in ({case_run_ids})")
        )
        await session.execute(text(f"delete from eval_task where id in ({TASK_FILTER})"))
        await session.execute(text("delete from eval_dataset where dataset_code like 'ISS-DS-%'"))
        await session.execute(text("delete from eval_case where case_code like 'ISS-CASE-%'"))
        await session.commit()


async def test_promote_failed_result_to_issue(client):
    data = await _prepare_failed_result(client)

    resp = await client.post(f"/issues/from-result/{data['fail_result_id']}")
    assert resp.status_code == 201
    issue = resp.json()
    assert issue["business_issue_type"] == "MARKETING_COMPLIANCE"
    assert issue["severity"] == "HIGH"
    assert issue["status"] == "PENDING"
    assert issue["source_case_run_id"] == data["case_run_id"]
    assert issue["source_eval_result_id"] == data["fail_result_id"]
    assert issue["issue_code"].startswith("ISSUE-")

    resp = await client.get(f"/issues/{issue['id']}/evidence")
    evidence = resp.json()
    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "EVALUATION_RESULT"
    assert "保证审批通过" in evidence[0]["actual_value"]["matched_content"]

    resp = await client.post(f"/issues/from-result/{data['fail_result_id']}")
    assert resp.status_code == 409


async def test_cannot_promote_passed_result(client):
    data = await _prepare_failed_result(client)
    resp = await client.post(f"/issues/from-result/{data['pass_result_id']}")
    assert resp.status_code == 409
    assert "only FAIL can be promoted" in resp.json()["detail"]

    resp = await client.post("/issues/from-result/99999999")
    assert resp.status_code == 404


async def test_manual_issue_and_status_transitions(client):
    data = await _prepare_failed_result(client)

    resp = await client.post(
        "/issues",
        json={
            "title": "人工登记的产品信息错误",
            "business_issue_type": "PRODUCT_INFORMATION_ERROR",
            "severity": "MEDIUM",
            "source_type": "MANUAL",
            "source_case_run_id": data["case_run_id"],
            "issue_code": f"TEST-ISSUE-{_suffix()}",
        },
    )
    assert resp.status_code == 201
    issue_id = resp.json()["id"]

    resp = await client.patch(f"/issues/{issue_id}", json={"status": "FIXED"})
    assert resp.json()["resolved_at"] is not None

    resp = await client.patch(f"/issues/{issue_id}", json={"status": "CLOSED"})
    closed = resp.json()
    assert closed["status"] == "CLOSED"
    assert closed["closed_at"] is not None

    resp = await client.post(
        "/issues",
        json={
            "title": "缺少来源的问题",
            "business_issue_type": "CONTENT_QUALITY",
            "severity": "LOW",
        },
    )
    assert resp.status_code == 400
    assert "at least one source" in resp.json()["detail"]


async def test_evidence_and_root_cause_analysis(client):
    data = await _prepare_failed_result(client)
    resp = await client.post(f"/issues/from-result/{data['fail_result_id']}")
    issue_id = resp.json()["id"]

    resp = await client.post(
        f"/issues/{issue_id}/evidence",
        json={
            "evidence_type": "TRACE_EVENT",
            "trace_id": "trace-demo-001",
            "expected_value": {"copy": "利率3.5%"},
            "actual_value": {"copy": "利率3.5% 保证审批通过"},
            "evidence_content": {"step": "compliance_check"},
        },
    )
    assert resp.status_code == 201

    resp = await client.get(f"/issues/{issue_id}/evidence")
    assert len(resp.json()) == 2

    resp = await client.post(
        f"/issues/{issue_id}/analyses",
        json={
            "analysis_summary": "违规词来自模板拼接，未做合规过滤",
            "candidate_causes": [
                {"cause": "PROMPT_ERROR", "confidence": 0.6},
                {"cause": "COMPLIANCE_RULE_ERROR", "confidence": 0.3},
            ],
            "analysis_method": "MANUAL",
            "confidence": "0.85",
            "confirmed_cause": "PROMPT_ERROR",
            "reviewer": "qa_lead",
        },
    )
    assert resp.status_code == 201
    analysis = resp.json()
    assert float(analysis["confidence"]) == 0.85
    assert analysis["reviewed_at"] is not None

    resp = await client.get(f"/issues/{issue_id}")
    issue = resp.json()
    assert issue["status"] == "ROOT_CAUSE_CONFIRMED"
    assert issue["confirmed_root_cause"] == "PROMPT_ERROR"

    resp = await client.post(
        f"/issues/{issue_id}/analyses",
        json={"analysis_summary": "再次排查，排除评测器问题", "confirmed_cause": "PROMPT_ERROR"},
    )
    assert resp.status_code == 201

    resp = await client.get(f"/issues/{issue_id}/analyses")
    assert len(resp.json()) == 2


async def test_link_regression_case_and_filter(client):
    data = await _prepare_failed_result(client)
    resp = await client.post(f"/issues/from-result/{data['fail_result_id']}")
    issue_id = resp.json()["id"]

    resp = await client.post(
        f"/issues/{issue_id}/cases",
        json={"case_id": data["case_id"], "relation_type": "ROOT_CASE"},
    )
    assert resp.status_code == 201

    resp = await client.post(
        f"/issues/{issue_id}/cases",
        json={"case_id": data["case_id"], "relation_type": "ROOT_CASE"},
    )
    assert resp.status_code == 409

    resp = await client.post(
        f"/issues/{issue_id}/cases",
        json={"case_id": data["case_id"], "relation_type": "REGRESSION_CASE"},
    )
    assert resp.status_code == 201

    resp = await client.get(f"/issues/{issue_id}/cases")
    assert [item["relation_type"] for item in resp.json()] == [
        "ROOT_CASE",
        "REGRESSION_CASE",
    ]

    resp = await client.get("/issues?severity=HIGH")
    assert any(item["id"] == issue_id for item in resp.json())

    resp = await client.get("/issues/99999999")
    assert resp.status_code == 404


async def test_issue_survives_source_run_deletion() -> None:
    suffix = _suffix()
    issue_code = f"ISS-DEL-{suffix}"
    run_code = f"ISS-DEL-RUN-{suffix}"
    try:
        async with AsyncSessionLocal() as session:
            constraints = await session.scalar(text(
                "select count(*) from pg_constraint"
                " where conname = 'ck_eval_issue_has_source'"
            ))
            assert constraints == 0
            run = AgentRun(run_code=run_code, run_mode="PRODUCTION", status="SUCCESS")
            session.add(run)
            await session.flush()
            issue = EvalIssue(
                issue_code=issue_code,
                title="来源运行待删除",
                business_issue_type="MARKETING_COMPLIANCE",
                severity="HIGH",
                source_type="ONLINE_RUN",
                source_run_id=run.id,
            )
            session.add(issue)
            await session.commit()
            run_id, issue_id = run.id, issue.id

        async with AsyncSessionLocal() as session:
            await session.execute(
                text("delete from agent_run where id = :id"), {"id": run_id}
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            issue = await session.get(EvalIssue, issue_id)
            assert issue is not None
            assert issue.source_run_id is None
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                text("delete from eval_issue where issue_code like 'ISS-DEL-%'")
            )
            await session.execute(
                text("delete from agent_run where run_code like 'ISS-DEL-RUN-%'")
            )
            await session.commit()
