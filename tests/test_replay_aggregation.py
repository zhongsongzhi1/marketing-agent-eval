"""回放运行复用源 case_run 时，按用例聚合（报告/趋势/问题）不得被回放结果污染。"""

import uuid
from decimal import Decimal

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseVersion,
    EvalResult,
)
from app.services import (
    dataset_service,
    execution_service,
    issue_service,
    report_service,
    task_service,
    trend_service,
)

TASK_FILTER = "select id from eval_task where task_code like 'REPLAY-AGG-%'"
CASE_RUNS = f"select id from eval_case_run where task_id in ({TASK_FILTER})"
RUNS = f"select id from agent_run where case_run_id in ({CASE_RUNS})"
RESULTS = f"select id from eval_result where case_run_id in ({CASE_RUNS}) or agent_run_id in ({RUNS})"


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_issue_evidence where issue_id in ("
                f" select id from eval_issue where source_eval_result_id in ({RESULTS}))"
            )
        )
        await session.execute(
            text(
                "delete from eval_issue where source_eval_result_id in ("
                f" {RESULTS}) or source_case_run_id in ({CASE_RUNS}) or source_run_id in ({RUNS})"
            )
        )
        await session.execute(text(f"delete from agent_event where agent_run_id in ({RUNS})"))
        await session.execute(
            text(
                f"delete from eval_result where case_run_id in ({CASE_RUNS}) or agent_run_id in ({RUNS})"
            )
        )
        await session.execute(text(f"delete from agent_run where id in ({RUNS})"))
        await session.execute(text(f"delete from eval_case_run where task_id in ({TASK_FILTER})"))
        await session.execute(text(f"delete from eval_task_dataset where task_id in ({TASK_FILTER})"))
        await session.execute(text(f"delete from eval_task where id in ({TASK_FILTER})"))
        await session.execute(text("delete from eval_dataset where dataset_code like 'REPLAY-AGG-%'"))
        await session.execute(text("delete from eval_case where case_code like 'REPLAY-AGG-%'"))
        await session.commit()


async def _make_dataset_version(suffix: str) -> int:
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session,
            dataset_code=f"REPLAY-AGG-DS-{suffix}",
            dataset_name="回放聚合数据集",
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        case = EvalCase(
            case_code=f"REPLAY-AGG-CASE-{suffix}",
            case_name="回放聚合用例",
            category="MARKETING_COMPLIANCE",
        )
        session.add(case)
        await session.flush()
        case_version = EvalCaseVersion(
            case_id=case.id,
            version=1,
            input_data={"channel": "SMS"},
            evaluation_specs={
                "marketing_compliance": {"enabled": True, "evaluator": "rule"}
            },
        )
        session.add(case_version)
        await session.flush()
        await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()
        return version.id


async def _make_task(
    suffix: str, tag: str, dataset_version_id: int, *, complete: bool = True
) -> tuple[int, int, int]:
    """建一个任务：用例执行成功 + 一条 PASS 结果。返回 (task_id, case_run_id, agent_run_id)。"""

    async with AsyncSessionLocal() as session:
        task = await task_service.create_task(
            session,
            task_code=f"REPLAY-AGG-TASK-{suffix}-{tag}",
            task_name=f"回放聚合 {tag}",
            evaluation_mode="REGRESSION",
            dataset_version_ids=[dataset_version_id],
            config_snapshot={"agent": {"version": tag}},
            evaluator_version="E1",
        )
        await task_service.start_task(session, task.id)
        case_run = (await task_service.list_case_runs(session, task.id))[0]
        case_run.run_status = "SUCCESS"
        agent_run = AgentRun(
            run_code=f"REPLAY-AGG-RUN-{suffix}-{tag}",
            case_run_id=case_run.id,
            run_mode="EVALUATION",
            status="SUCCESS",
            agent_version="A1",
            input_data={"channel": "SMS"},
            output_data={"draft": "装修贷款年化 3.6%"},
        )
        session.add(agent_run)
        await session.flush()
        session.add(
            EvalResult(
                case_run_id=case_run.id,
                agent_run_id=agent_run.id,
                evaluator_name="marketing_compliance_rule_evaluator",
                evaluator_type="RULE",
                metric_name="marketing_compliance",
                score=Decimal("1.0000"),
                status="PASS",
                details={"risk_level": "LOW"},
                evaluator_version="E1",
            )
        )
        if complete:
            await task_service.complete_task(session, task.id)
        await session.commit()
        return task.id, case_run.id, agent_run.id


async def _add_replay_failure(
    suffix: str, case_run_id: int, source_run_id: int
) -> None:
    async with AsyncSessionLocal() as session:
        replay = AgentRun(
            run_code=f"REPLAY-AGG-REPLAY-{suffix}",
            case_run_id=case_run_id,
            source_run_id=source_run_id,
            run_mode="REPLAY",
            status="SUCCESS",
            agent_version="A1",
            input_data={"channel": "SMS"},
            output_data={"draft": "装修贷款年化 3.6%"},
        )
        session.add(replay)
        await session.flush()
        session.add(
            EvalResult(
                case_run_id=case_run_id,
                agent_run_id=replay.id,
                evaluator_name="marketing_compliance_rule_evaluator",
                evaluator_type="RULE",
                metric_name="marketing_compliance",
                score=Decimal("0.0000"),
                status="FAIL",
                details={"risk_level": "HIGH", "reason": "回放输出命中禁用词"},
                evaluator_version="E1",
            )
        )
        await session.commit()


async def _prepare(suffix: str) -> dict[str, int]:
    """基线任务与当前任务各一条 PASS 用例，当前用例再挂一条同 case_run 的 FAIL 回放。"""

    dataset_version_id = await _make_dataset_version(suffix)
    baseline_id, _, _ = await _make_task(suffix, "base", dataset_version_id)
    current_id, current_case_run_id, source_run_id = await _make_task(
        suffix, "cur", dataset_version_id
    )
    await _add_replay_failure(suffix, current_case_run_id, source_run_id)
    return {"baseline": baseline_id, "current": current_id}


async def test_replay_results_excluded_from_report_trend_and_issues() -> None:
    suffix = uuid.uuid4().hex[:8]
    ids = await _prepare(suffix)
    try:
        async with AsyncSessionLocal() as session:
            report = await report_service.build_task_report(
                session, ids["current"], include_trend=False
            )
            assert len(report["cases"]) == 1
            case = report["cases"][0]
            assert case["outcome"] == "PASSED"
            assert [(item["metric_name"], item["status"]) for item in case["results"]] == [
                ("marketing_compliance", "PASS")
            ]
            assert case["draft"] == "装修贷款年化 3.6%"
            assert [(item["metric_name"], item["passed"], item["failed"]) for item in report["metrics"]] == [
                ("marketing_compliance", 1, 0)
            ]
            assert report["summary"]["passed_cases"] == 1
            assert report["summary"]["failed_cases"] == 0

            trend = await trend_service.compare_tasks(session, ids["current"])
            assert trend["verdict"] == "UNCHANGED"
            assert trend["new_failures"] == []
            assert trend["current"]["passed_cases"] == 1

        async with AsyncSessionLocal() as session:
            issues, skipped = await issue_service.promote_failed_results(
                session, ids["current"]
            )
            await session.commit()
            assert issues == []
            assert skipped == 0
    finally:
        await _cleanup()


async def test_replay_failure_does_not_block_task_gate() -> None:
    """源运行全 PASS、回放产生 FAIL 时，complete_task 的门禁仍应 PASSED。"""

    suffix = uuid.uuid4().hex[:8]
    dataset_version_id = await _make_dataset_version(suffix)
    try:
        task_id, case_run_id, source_run_id = await _make_task(
            suffix, "gate", dataset_version_id, complete=False
        )
        await _add_replay_failure(f"{suffix}-gate", case_run_id, source_run_id)

        async with AsyncSessionLocal() as session:
            task = await task_service.complete_task(session, task_id)
            await session.commit()
            assert task.status == "SUCCESS"
            assert task.passed_cases == 1
            assert task.gate_status == "PASSED"
    finally:
        await _cleanup()


async def test_report_keeps_offline_results_without_agent_run() -> None:
    """agent_run_id 为 NULL 的离线结果关联 case_run，不得被回放排除条件误伤。"""

    suffix = uuid.uuid4().hex[:8]
    dataset_version_id = await _make_dataset_version(suffix)
    try:
        task_id, case_run_id, _ = await _make_task(suffix, "off", dataset_version_id)
        async with AsyncSessionLocal() as session:
            session.add(
                EvalResult(
                    case_run_id=case_run_id,
                    agent_run_id=None,
                    evaluator_name="content_quality_rule_evaluator",
                    evaluator_type="RULE",
                    metric_name="content_quality",
                    score=Decimal("1.0000"),
                    status="PASS",
                    details={"length": 12},
                    evaluator_version="E1",
                )
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            report = await report_service.build_task_report(
                session, task_id, include_trend=False
            )
            metrics = {
                item["metric_name"]: (item["passed"], item["failed"])
                for item in report["metrics"]
            }
            assert metrics["content_quality"] == (1, 0)
            assert report["cases"][0]["outcome"] == "PASSED"
            assert "content_quality" in {
                item["metric_name"] for item in report["cases"][0]["results"]
            }
    finally:
        await _cleanup()


async def test_list_case_run_results_excludes_replay_results() -> None:
    """同一 case_run 同时存在原始 PASS 与回放 FAIL 时，结果查询只返回原始结果。"""

    suffix = uuid.uuid4().hex[:8]
    dataset_version_id = await _make_dataset_version(suffix)
    try:
        task_id, case_run_id, source_run_id = await _make_task(
            suffix, "list", dataset_version_id
        )
        await _add_replay_failure(f"{suffix}-list", case_run_id, source_run_id)

        async with AsyncSessionLocal() as session:
            results = await execution_service.list_case_run_results(
                session, task_id, case_run_id
            )
            assert len(results) == 1
            assert results[0].agent_run_id == source_run_id
            assert results[0].metric_name == "marketing_compliance"
            assert results[0].status == "PASS"
    finally:
        await _cleanup()
