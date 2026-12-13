import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.cli import EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentRun, EvalCase, EvalCaseVersion, EvalResult
from app.services import dataset_service, task_service


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    await _cleanup()


async def _cleanup(prefix: str = "REPORT") -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_result where case_run_id in ("
                " select id from eval_case_run where task_id in ("
                f"  select id from eval_task where task_code like '{prefix}-%'))"
            )
        )
        await session.execute(
            text(
                "delete from agent_run where case_run_id in ("
                " select id from eval_case_run where task_id in ("
                f"  select id from eval_task where task_code like '{prefix}-%'))"
            )
        )
        await session.execute(
            text(f"delete from eval_task where task_code like '{prefix}-%'")
        )
        await session.execute(
            text(f"delete from eval_dataset where dataset_code like '{prefix}-%'")
        )
        await session.execute(
            text(f"delete from eval_case where case_code like '{prefix}-%'")
        )
        await session.commit()


async def _make_task_with_results(suffix: str) -> int:
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"REPORT-DS-{suffix}", dataset_name="报告数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        cases = []
        for index, code in enumerate(("PASS-CASE", "FAIL-CASE")):
            case = EvalCase(
                case_code=f"REPORT-{suffix}-{code}",
                case_name=f"用例 {code}",
                category="MARKETING_COMPLIANCE",
            )
            session.add(case)
            await session.flush()
            case_version = EvalCaseVersion(
                case_id=case.id, version=1, input_data={"index": index}
            )
            session.add(case_version)
            await session.flush()
            await dataset_service.add_case(session, version.id, case_version.id)
            cases.append(case_version)
        await dataset_service.publish(session, version.id)

        task = await task_service.create_task(
            session,
            task_code=f"REPORT-TASK-{suffix}",
            task_name="报告演示任务",
            evaluation_mode="REGRESSION",
            dataset_version_ids=[version.id],
            config_snapshot={"channel": "WeChat"},
            evaluator_version="E1",
        )
        await task_service.start_task(session, task.id)
        runs = await task_service.list_case_runs(session, task.id)

        for index, run in enumerate(runs):
            run.run_status = "SUCCESS"
            agent_run = AgentRun(
                run_code=f"REPORT-RUN-{suffix}-{index}",
                case_run_id=run.id,
                status="SUCCESS",
                run_mode="EVALUATION",
                trace_id=f"trace-{index}",
                output_data={"draft": "<script>alert(1)</script>装修贷款 3.6%"},
            )
            session.add(agent_run)
            await session.flush()
            status = "PASS" if index == 0 else "FAIL"
            session.add(
                EvalResult(
                    case_run_id=run.id,
                    agent_run_id=agent_run.id,
                    evaluator_name="marketing_compliance",
                    evaluator_type="RULE",
                    metric_name="marketing_compliance",
                    evaluator_version="E1",
                    status=status,
                    score=Decimal("1.0000") if status == "PASS" else Decimal("0.0000"),
                    details=(
                        {"reason": "未命中违规表达"}
                        if status == "PASS"
                        else {
                            "rule_code": "RISK_001",
                            "matched_content": "百分百下款",
                            "risk_level": "HIGH",
                            "reason": "命中违规表达",
                        }
                    ),
                )
            )
        await session.commit()
        await task_service.complete_task(session, task.id)
        await session.commit()
        return task.id


async def test_report_renders_html_with_evidence(client):
    suffix = uuid.uuid4().hex[:6]
    task_id = await _make_task_with_results(suffix)

    resp = await client.get(f"/tasks/{task_id}/report")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")

    body = resp.text
    assert "报告演示任务" in body
    assert f"REPORT-{suffix}-FAIL-CASE" in body
    assert "门禁 BLOCKED" in body
    assert "百分百下款" in body
    assert "marketing_compliance" in body
    # 用户内容必须被转义，不能把脚本注入报告
    assert "&lt;script&gt;" in body
    assert "<script>alert(1)</script>" not in body


async def test_report_download_disposition(client):
    suffix = uuid.uuid4().hex[:6]
    task_id = await _make_task_with_results(suffix)
    resp = await client.get(f"/tasks/{task_id}/report", params={"download": "true"})
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]


async def test_report_unknown_task(client):
    resp = await client.get("/tasks/99999999/report")
    assert resp.status_code == 404


async def test_cli_writes_report_file(client, tmp_path):
    # 复用 client fixture 保证测试数据被清理
    suffix = uuid.uuid4().hex[:6]
    task_id = await _make_task_with_results(suffix)
    out_path = tmp_path / "report.html"

    exit_code = await async_main(
        ["report", "--task-id", str(task_id), "--out", str(out_path), "--no-trend"]
    )
    assert exit_code == EXIT_PASSED
    assert out_path.exists()
    content = out_path.read_text(encoding="utf-8")
    assert f"REPORT-TASK-{suffix}" in content
    assert "百分百下款" in content
