import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseVersion,
    EvalIssue,
    EvalIssueAnalysis,
    EvalIssueCase,
    EvalIssueEvidence,
    EvalResult,
    EvalTask,
)

TASK_IDS = "select id from eval_task where task_code like 'UI-TASK-%'"
RUN_IDS = "select id from agent_run where run_code like 'UI-RUN-%'"


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    # 只清理 UI- 前缀的种子数据，按外键依赖倒序删除
    async with AsyncSessionLocal() as session:
        for sql in (
            "delete from eval_issue where issue_code like 'UI-ISSUE-%'",
            f"delete from eval_result where agent_run_id in ({RUN_IDS})",
            f"delete from agent_run where id in ({RUN_IDS})",
            "delete from eval_case where case_code like 'UI-%'",
            f"delete from eval_task where id in ({TASK_IDS})",
        ):
            await session.execute(text(sql))
        await session.commit()


async def _seed() -> dict:
    """种一条任务、一条用例版本、一条 FAIL 结果及其问题，覆盖三类浏览页。"""

    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        task = EvalTask(
            task_code=f"UI-TASK-{suffix}",
            task_name="UI 任务",
            evaluation_mode="OFFLINE",
            status="SUCCESS",
            gate_status="PASSED",
            agent_version="UI-A1",
            prompt_version="UI-P1",
            model_version="UI-M1",
            config_snapshot={"gate": {"min_pass_rate": 1.0}},
            total_cases=1,
            success_cases=1,
            passed_cases=1,
        )
        case = EvalCase(
            case_code=f"UI-CASE-{suffix}",
            case_name="UI 用例",
            category="PRODUCT_ACCURACY",
        )
        session.add_all([task, case])
        await session.flush()
        version = EvalCaseVersion(
            case_id=case.id,
            version=1,
            input_data={"query": "UI 输入"},
            expected_facts={"facts": ["UI 事实"]},
            evaluation_specs={"metric": "ui_metric"},
            source="MANUAL",
            approval_status="APPROVED",
        )
        run = AgentRun(run_code=f"UI-RUN-{suffix}", run_mode="EVALUATION", status="SUCCESS")
        session.add_all([version, run])
        await session.flush()
        result = EvalResult(
            agent_run_id=run.id,
            evaluator_name="ui_evaluator",
            evaluator_type="RULE",
            metric_name="ui_metric",
            status="FAIL",
        )
        session.add(result)
        await session.flush()
        issue = EvalIssue(
            issue_code=f"UI-ISSUE-{suffix}",
            title="UI 问题",
            business_issue_type="CONTENT_QUALITY",
            severity="HIGH",
            status="ANALYZING",
            source_type="OFFLINE_EVALUATION",
            source_run_id=run.id,
            source_eval_result_id=result.id,
        )
        session.add(issue)
        await session.flush()
        session.add_all(
            [
                EvalIssueAnalysis(
                    issue_id=issue.id,
                    analysis_method="MANUAL",
                    analysis_summary="UI 根因分析",
                    confidence=Decimal("0.8000"),
                    confirmed_cause="DATA_ERROR",
                    reviewer="ui_reviewer",
                ),
                EvalIssueEvidence(
                    issue_id=issue.id,
                    evidence_type="INPUT_DATA",
                    evidence_source="ui_source",
                    trace_id="ui-trace",
                    expected_value={"value": 1},
                    actual_value={"value": 2},
                    evidence_content={"note": "UI 证据"},
                ),
                EvalIssueCase(
                    issue_id=issue.id,
                    case_id=case.id,
                    case_version_id=version.id,
                    relation_type="ROOT_CASE",
                ),
            ]
        )
        await session.commit()
        return {
            "task_id": task.id,
            "task_code": task.task_code,
            "task_name": task.task_name,
            "case_id": case.id,
            "case_code": case.case_code,
            "issue_id": issue.id,
            "issue_code": issue.issue_code,
        }


async def test_ui_pages(client):
    seeded = await _seed()

    overview = await client.get("/ui")
    assert overview.status_code == 200
    assert overview.headers["content-type"].startswith("text/html")
    assert "评测浏览" in overview.text and "任务数" in overview.text

    tasks = await client.get("/ui/tasks", params={"status": "SUCCESS", "evaluation_mode": "OFFLINE"})
    assert tasks.status_code == 200
    assert seeded["task_code"] in tasks.text
    assert "上一页" in tasks.text and "下一页" in tasks.text

    task_detail = await client.get(f"/ui/tasks/{seeded['task_id']}")
    assert task_detail.status_code == 200
    assert seeded["task_name"] in task_detail.text
    assert f"/tasks/{seeded['task_id']}/report" in task_detail.text

    cases = await client.get("/ui/cases", params={"category": "PRODUCT_ACCURACY"})
    assert cases.status_code == 200
    assert seeded["case_code"] in cases.text

    case_detail = await client.get(f"/ui/cases/{seeded['case_id']}")
    assert case_detail.status_code == 200
    assert "版本 1" in case_detail.text and "APPROVED" in case_detail.text
    assert "input_data" in case_detail.text

    issues = await client.get("/ui/issues", params={"severity": "HIGH"})
    assert issues.status_code == 200
    assert seeded["issue_code"] in issues.text

    issue_detail = await client.get(f"/ui/issues/{seeded['issue_id']}")
    assert issue_detail.status_code == 200
    assert "根因分析" in issue_detail.text and "证据" in issue_detail.text
    assert "关联用例" in issue_detail.text and f"/ui/cases/{seeded['case_id']}" in issue_detail.text


async def test_ui_not_found_and_query_guard(client):
    assert (await client.get("/ui/tasks/99999999")).status_code == 404
    assert (await client.get("/ui/cases/99999999")).status_code == 404
    assert (await client.get("/ui/issues/99999999")).status_code == 404
    missing = await client.get("/ui/cases/99999999")
    assert "返回用例列表" in missing.text

    assert (await client.get("/ui/tasks", params={"limit": 1000})).status_code == 422
    assert (await client.get("/ui/cases", params={"offset": -1})).status_code == 422
