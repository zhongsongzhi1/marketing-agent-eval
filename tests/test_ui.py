import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseRun,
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
            f"delete from eval_task where id in ({TASK_IDS})",
            "delete from eval_case where case_code like 'UI-%'",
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
            created_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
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
        session.add(version)
        await session.flush()
        case_run = EvalCaseRun(
            task_id=task.id,
            case_version_id=version.id,
            attempt_no=1,
            run_status="SUCCESS",
            input_data={"query": "UI 输入"},
        )
        session.add(case_run)
        await session.flush()
        run = AgentRun(
            run_code=f"UI-RUN-{suffix}",
            case_run_id=case_run.id,
            run_mode="EVALUATION",
            status="SUCCESS",
            output_data={"draft": "UI 输出"},
        )
        session.add(run)
        await session.flush()
        result = EvalResult(
            case_run_id=case_run.id,
            agent_run_id=run.id,
            evaluator_name="ui_evaluator",
            evaluator_type="RULE",
            metric_name="ui_metric",
            score=Decimal("0.5000"),
            status="FAIL",
            details={"reason": "UI 失败详情"},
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
            "case_run_id": case_run.id,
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
    assert "执行明细" in task_detail.text
    assert f"Case Run #{seeded['case_run_id']}" in task_detail.text
    assert "ui_metric" in task_detail.text and "UI 失败详情" in task_detail.text
    assert "UI 输出" in task_detail.text
    assert f"/ui/cases/{seeded['case_id']}" in task_detail.text
    # UTC 00:00 应显示为北京时间 08:00
    assert "2026-01-01 08:00:00" in task_detail.text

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


async def test_ui_search_sort_and_total(client):
    seeded = await _seed()

    tasks = await client.get("/ui/tasks", params={"q": seeded["task_code"]})
    assert tasks.status_code == 200
    assert seeded["task_code"] in tasks.text
    assert "共 1 条任务" in tasks.text
    assert 'name="q"' in tasks.text and 'name="sort"' in tasks.text
    assert "<select" in tasks.text
    # 总数为 1 且每页 20，下一页应为禁用文本
    assert '<span class="off">下一页</span>' in tasks.text

    sorted_tasks = await client.get("/ui/tasks", params={"sort": "created_at_asc"})
    assert sorted_tasks.status_code == 200
    assert "创建时间正序" in sorted_tasks.text
    assert seeded["task_code"] in sorted_tasks.text

    cases = await client.get("/ui/cases", params={"q": seeded["case_code"]})
    assert cases.status_code == 200
    assert seeded["case_code"] in cases.text and "共 1 条用例" in cases.text

    sorted_cases = await client.get("/ui/cases", params={"sort": "created_at_desc"})
    assert sorted_cases.status_code == 200 and "创建时间倒序" in sorted_cases.text

    issues = await client.get(
        "/ui/issues", params={"q": seeded["issue_code"], "severity": "HIGH"}
    )
    assert issues.status_code == 200
    assert seeded["issue_code"] in issues.text and "共 1 条问题" in issues.text

    # 非法排序值回退默认排序，不报错
    fallback = await client.get("/ui/tasks", params={"sort": "not-a-sort"})
    assert fallback.status_code == 200 and "最新创建（ID 倒序）" in fallback.text

    # 通配符字符按字面匹配，不放大结果
    wildcard = await client.get("/ui/tasks", params={"q": "%"})
    assert wildcard.status_code == 200 and seeded["task_code"] not in wildcard.text
