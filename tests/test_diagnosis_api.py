import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.cli import EXIT_ERROR, EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentRun, EvalIssue, EvalProductSnapshot, EvalResult


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = "select id from agent_run where run_code like 'DIAG-%'"
        statements = [
            "delete from eval_issue where issue_code like 'DIAG-%'",
            f"delete from eval_result where agent_run_id in ({runs})",
            f"delete from agent_run where id in ({runs})",
            "delete from eval_product_snapshot where snapshot_code like 'DIAG-%'",
            "delete from eval_case where case_code like 'REGCASE-DIAG-%'",
        ]
        for statement in statements:
            await session.execute(text(statement))
        await session.commit()


async def _seed() -> int:
    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        snapshot = EvalProductSnapshot(
            snapshot_code=f"DIAG-SNAP-{suffix}",
            product_code="P1",
            product_data={"interest_rate": "3.5%"},
            data_hash="d" * 8,
        )
        run = AgentRun(
            run_code=f"DIAG-RUN-{suffix}",
            run_mode="EVALUATION",
            status="SUCCESS",
            input_data={"channel": "SMS"},
            output_data={"draft": "利率3.5% 保证审批通过"},
        )
        session.add_all([snapshot, run])
        await session.flush()
        run.product_snapshot_id = snapshot.id
        result = EvalResult(
            agent_run_id=run.id,
            evaluator_name="marketing_compliance_rule_evaluator",
            evaluator_type="RULE",
            metric_name="marketing_compliance",
            score=0,
            status="FAIL",
            details={
                "evaluator": "rule",
                "matched_content": ["保证审批通过"],
                "risk_level": "HIGH",
            },
        )
        session.add(result)
        await session.flush()
        issue = EvalIssue(
            issue_code=f"DIAG-{suffix}",
            title="违规文案未拦截",
            business_issue_type="MARKETING_COMPLIANCE",
            severity="HIGH",
            source_run_id=run.id,
            source_eval_result_id=result.id,
        )
        session.add(issue)
        await session.commit()
        return issue.id


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    await _cleanup()


async def test_diagnose_regression_case_and_cli(client, capsys) -> None:
    issue_id = await _seed()

    resp = await client.post(f"/issues/{issue_id}/diagnose", json={"use_llm": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["analysis_method"] == "RULE"
    assert body["required_manual_review"] is True
    assert body["candidates"][0]["cause"] == "PROMPT_ERROR"
    assert len((await client.get(f"/issues/{issue_id}/analyses")).json()) == 1

    first = await client.post(f"/issues/{issue_id}/regression-case", json={"tags": ["smoke"]})
    assert first.status_code == 201
    payload = first.json()
    assert payload["case_code"].startswith("REGCASE-")
    assert payload["version"] == 1
    assert {"regression", "smoke"} <= set(payload["tags"])

    second = await client.post(f"/issues/{issue_id}/regression-case", json={})
    assert second.status_code == 201
    assert second.json()["case_id"] == payload["case_id"]

    assert (await client.post("/issues/99999999/diagnose", json={"use_llm": False})).status_code == 404

    assert (
        await async_main(["diagnose", "--issue-id", str(issue_id), "--no-llm", "--json"])
        == EXIT_PASSED
    )
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["issue_id"] == issue_id
    assert report["analysis_method"] == "RULE"

    assert (
        await async_main(["case-from-issue", "--issue-id", str(issue_id), "--json"])
        == EXIT_PASSED
    )
    cli_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert cli_payload["case_code"].startswith("REGCASE-")
    assert cli_payload["version"] == 1

    assert (
        await async_main(["diagnose", "--issue-id", "99999999", "--no-llm", "--json"])
        == EXIT_ERROR
    )
