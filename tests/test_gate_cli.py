import json

import pytest
from sqlalchemy import delete, select, text

from app.agent.runner import StaticAgentRunner
from app.cli import EXIT_BLOCKED, EXIT_ERROR, EXIT_PASSED, async_main
from app.services.task_service import InvalidTaskStateError, evaluate_gate
from app.core.database import AsyncSessionLocal
from app.models import EvalCase, EvalCaseVersion, EvalDataset, EvalTask
from app.services import dataset_service, issue_service


async def _make_dataset(code: str, specs: dict, input_data: dict | None = None) -> None:
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=code, dataset_name=code
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        case = EvalCase(case_code=f"{code}-C1", case_name="门禁用例", category="COMPLIANCE")
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id,
            version=1,
            input_data=input_data or {"channel": "WeChat"},
            evaluation_specs=specs,
        )
        session.add(case_version)
        await session.flush()
        await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()


async def _cleanup(code: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_issue where source_eval_result_id in ("
                " select r.id from eval_result r"
                " join eval_case_run cr on cr.id = r.case_run_id"
                " join eval_task t on t.id = cr.task_id"
                " where t.task_code like :prefix)"
            ),
            {"prefix": f"{code}%"},
        )
        await session.execute(delete(EvalTask).where(EvalTask.task_code.like(f"{code}%")))
        await session.execute(delete(EvalDataset).where(EvalDataset.dataset_code == code))
        await session.execute(delete(EvalCase).where(EvalCase.case_code.like(f"{code}%")))
        await session.commit()


async def test_gate_blocks_and_promotes_issues(monkeypatch, capsys):
    code = "GATE-FAIL-001"
    await _make_dataset(code, {"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
    monkeypatch.setattr(
        "app.cli.get_agent_runner",
        lambda: StaticAgentRunner({"draft": "家装贷款 百分百下款 秒到账"}),
    )
    try:
        exit_code = await async_main(
            [
                "run",
                "--dataset-code",
                code,
                "--task-code",
                f"{code}-T1",
                "--json",
                "--timeout",
                "60",
            ]
        )
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        assert exit_code == EXIT_BLOCKED
        assert summary["status"] == "SUCCESS"
        assert summary["gate_status"] == "BLOCKED"
        assert summary["issues_created"] == 1
        assert summary["failing_results"][0]["metric"] == "marketing_compliance"

        # 同一任务再次沉淀不会重复建问题
        async with AsyncSessionLocal() as session:
            issues, existing = await issue_service.promote_failed_results(
                session, summary["task_id"]
            )
            await session.commit()
        assert issues == []
        assert existing == 1
    finally:
        await _cleanup(code)


async def test_gate_passes_when_all_metrics_pass(monkeypatch, capsys):
    code = "GATE-PASS-001"
    await _make_dataset(
        code,
        {
            "product_accuracy": {
                "enabled": True,
                "evaluator": "rule",
                "checks": ["interest_rate"],
            },
            "marketing_compliance": {"enabled": True, "evaluator": "rule"},
        },
    )
    monkeypatch.setattr(
        "app.cli.get_agent_runner",
        lambda: StaticAgentRunner({"draft": "家装贷款 年化3.6% 3天放款"}),
    )
    try:
        exit_code = await async_main(
            [
                "run",
                "--dataset-code",
                code,
                "--task-code",
                f"{code}-T1",
                "--json",
                "--timeout",
                "60",
            ]
        )
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        assert exit_code == EXIT_PASSED
        assert summary["gate_status"] == "PASSED"
        assert summary["passed_cases"] == 1
        assert summary["issues_created"] == 0
        assert summary["failing_results"] == []
    finally:
        await _cleanup(code)


async def test_gate_reports_missing_dataset(capsys):
    exit_code = await async_main(["run", "--dataset-code", "NO-SUCH-DATASET"])
    assert exit_code == 1
    assert "not found" in capsys.readouterr().err


async def test_gate_reports_unpublished_dataset(capsys):
    code = "GATE-DRAFT-001"
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=code, dataset_name=code
        )
        await dataset_service.create_version(session, dataset.id, version="V1")
        await session.commit()
    try:
        exit_code = await async_main(["run", "--dataset-code", code])
        assert exit_code == 1
        assert "no published version" in capsys.readouterr().err
    finally:
        await _cleanup(code)


async def test_promote_failed_results_is_idempotent_per_task(monkeypatch):
    """直接验证批量沉淀：第二次调用返回 0 个新建、N 个已存在。"""

    code = "PROMOTE-001"
    await _make_dataset(code, {"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
    monkeypatch.setattr(
        "app.cli.get_agent_runner",
        lambda: StaticAgentRunner({"draft": "稳赚不赔 零风险"}),
    )
    try:
        await async_main(
            [
                "run",
                "--dataset-code",
                code,
                "--task-code",
                f"{code}-T1",
                "--no-promote-issues",
                "--json",
            ]
        )
        async with AsyncSessionLocal() as session:
            task_id = await session.scalar(
                select(EvalTask.id).where(EvalTask.task_code.like(f"{code}%"))
            )
            first, _ = await issue_service.promote_failed_results(session, task_id)
            await session.commit()
            second, existing = await issue_service.promote_failed_results(session, task_id)
            await session.commit()

        assert len(first) == 1
        assert first[0].business_issue_type == "MARKETING_COMPLIANCE"
        assert second == []
        assert existing == 1
    finally:
        await _cleanup(code)


def test_evaluate_gate_unit():
    assert evaluate_gate(0, 0, 1, None) is None and evaluate_gate(1, 0, 1, None) == "PASSED"
    assert evaluate_gate(9, 1, 10, None) == "BLOCKED"
    assert evaluate_gate(19, 1, 20, {"min_pass_rate": 0.9, "max_failed_cases": 1}) == "PASSED"
    assert evaluate_gate(19, 1, 20, {"min_pass_rate": 0.95, "max_failed_cases": 1}) == "BLOCKED"
    assert evaluate_gate(19, 0, 20, {"block_on": ["FAIL", "ERROR"]}) == "BLOCKED"
    for bad in ({"min_pass_rate": 1.5}, {"max_failed_cases": -1}, {"block_on": []}):
        with pytest.raises(InvalidTaskStateError):
            evaluate_gate(1, 0, 1, bad)


async def test_gate_flags_relax_blocking(monkeypatch, capsys):
    code = "GATE-THR-001"
    await _make_dataset(code, {"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
    monkeypatch.setattr("app.cli.get_agent_runner", lambda: StaticAgentRunner({"draft": "百分百下款 秒到账"}))
    try:
        exit_code = await async_main(["run", "--dataset-code", code, "--task-code", f"{code}-T1", "--min-pass-rate", "0", "--max-failed-cases", "1", "--json", "--timeout", "60"])
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert exit_code == EXIT_PASSED and summary["gate_status"] == "PASSED" and summary["failing_results"]
        async with AsyncSessionLocal() as session:
            config = await session.scalar(select(EvalTask.config_snapshot).where(EvalTask.id == summary["task_id"]))
        assert config["gate"] == {"min_pass_rate": 0.0, "max_failed_cases": 1}
    finally:
        await _cleanup(code)


async def test_gate_rejects_invalid_min_pass_rate(capsys):
    assert await async_main(["run", "--dataset-code", "GATE-THR-NONE", "--min-pass-rate", "1.5"]) == EXIT_ERROR
    assert "0,1" in capsys.readouterr().err
