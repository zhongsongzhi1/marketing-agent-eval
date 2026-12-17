import uuid
from datetime import datetime, timedelta, timezone
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from app.cli import EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentChangeRecord, AgentRun, EvalIssue, EvalTask
from app.services import dashboard_service


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'DASH-%'"
        runs = "select id from agent_run where run_code like 'DASH-%'"
        for sql in ("delete from eval_issue where issue_code like 'DASH-%'", "delete from agent_change_record where change_code like 'DASH-%'", f"delete from eval_result where agent_run_id in ({runs})", f"delete from agent_run where id in ({runs})", f"delete from eval_task where id in ({tasks})"):
            await session.execute(text(sql))
        await session.commit()


async def _seed() -> dict[str, str]:
    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"DASH-TASK-{suffix}", task_name="<script>alert(1)</script>", evaluation_mode="REGRESSION", status="SUCCESS", total_cases=2, passed_cases=1, gate_status="BLOCKED", completed_at=datetime.now(timezone.utc))
        change = AgentChangeRecord(change_code=f"DASH-CHANGE-{suffix}", change_type="UPDATE", object_type="PROMPT", new_version="P3")
        run = AgentRun(run_code=f"DASH-RUN-{suffix}", run_mode="PRODUCTION", status="SUCCESS", input_data={"channel": "SMS"})
        session.add_all([task, change, run]); await session.flush()
        session.add(EvalIssue(issue_code=f"DASH-ISSUE-{suffix}", title="看板问题", business_issue_type="MARKETING_COMPLIANCE", severity="HIGH", status="PENDING", source_type="MANUAL", source_run_id=run.id))
        session.add(EvalIssue(issue_code=f"DASH-ISSUE-OLD-{suffix}", title="窗口外问题", business_issue_type="MARKETING_COMPLIANCE", severity="LOW", status="PENDING", source_type="MANUAL", source_run_id=run.id, created_at=datetime.now(timezone.utc) - timedelta(days=30)))
        await session.commit()
        return {"task_code": task.task_code, "change_code": change.change_code}


async def test_dashboard_service_html_api_and_cli(client, tmp_path):
    seeded = await _seed()
    async with AsyncSessionLocal() as session:
        report = await dashboard_service.build_dashboard(session, days=7)
    mine = next(item for item in report["recent_tasks"] if item["task_code"] == seeded["task_code"])
    assert mine["pass_rate"] == 0.5 and mine["gate_status"] == "BLOCKED" and mine["completed_at"]
    assert report["online"]["dimension"] == "product_code" and report["issues"]["total"] >= 1
    async with AsyncSessionLocal() as session:
        recent_issue_count = await session.scalar(text(
            "select count(*) from eval_issue where created_at >= now() - interval '7 days'"
        ))
        old_count = await session.scalar(text(
            "select count(*) from eval_issue where issue_code like 'DASH-ISSUE-OLD-%'"
        ))
    assert report["issues"]["total"] == int(recent_issue_count)
    assert old_count == 1 and report["issues"]["total"] < int(recent_issue_count) + int(old_count)
    assert any(item["change_code"] == seeded["change_code"] for item in report["changes"])
    page = await client.get("/dashboard", params={"days": 7})
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "评测看板" in page.text and "&lt;script&gt;" in page.text and "<script>alert(1)</script>" not in page.text
    assert (await client.get("/dashboard", params={"days": 0})).status_code == 422
    assert {"recent_tasks", "task_daily", "online", "issues", "changes"} <= set((await client.get("/dashboard/summary", params={"days": 7})).json())
    out_path = tmp_path / "dashboard.html"
    assert await async_main(["dashboard", "--days", "7", "--out", str(out_path)]) == EXIT_PASSED
    assert "评测看板" in out_path.read_text(encoding="utf-8")
