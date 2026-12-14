import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from app.agent.runner import AgentRunResult, StaticAgentRunner
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.evaluation.llm_judge import JudgeVerdict
from app.models import AgentRun, EvalCase, EvalCaseRun, EvalCaseVersion, EvalResult, EvalTask
from app.services import replay_service, transcript_service


class FakeJudge:
    async def judge(self, **kwargs):
        return JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺可投放")


class FailingRunner:
    """模拟 Agent 执行异常，用于验证回放失败路径。"""

    async def run(self, *, input_data, product_data, config):
        raise RuntimeError("agent exploded")


class RecordingRunner:
    """记录收到的 config，用于验证回放继承源任务配置。"""

    def __init__(self) -> None:
        self.configs: list[dict] = []

    async def run(self, *, input_data, product_data, config):
        self.configs.append(dict(config))
        return AgentRunResult(output_data={"draft": "装修贷款年化 3.6%"})


def _passing_judge(monkeypatch) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'REPLAY-TEST-TASK-%'"
        case_runs = f"select id from eval_case_run where task_id in ({tasks})"
        runs = (
            f"select id from agent_run where case_run_id in ({case_runs}) or run_code like 'ONLINE-REPLAY-%'"
            " or source_run_id in (select id from agent_run where run_code like 'ONLINE-REPLAY-%')"
        )
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs}) or case_run_id in ({case_runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.execute(text(f"delete from eval_case_run where task_id in ({tasks})"))
        await session.execute(text(f"delete from eval_task where id in ({tasks})"))
        await session.execute(text("delete from eval_case where case_code like 'REPLAY-TEST-CASE-%'"))
        await session.commit()


async def _result_sets() -> tuple[int, int]:
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"REPLAY-TEST-TASK-{uuid.uuid4().hex[:8]}", task_name="回放任务", evaluation_mode="OFFLINE", status="RUNNING", config_snapshot={"variant_index": 2, "agent": {"version": "A1"}})
        case = EvalCase(case_code=f"REPLAY-TEST-CASE-{uuid.uuid4().hex[:8]}", case_name="回放用例", category="CONTENT_QUALITY")
        session.add_all([task, case])
        await session.flush()
        version = EvalCaseVersion(case_id=case.id, version=1, input_data={"channel": "SMS"}, evaluation_specs={"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
        session.add(version)
        await session.flush()
        case_run = EvalCaseRun(task_id=task.id, case_version_id=version.id, run_status="SUCCESS", input_data={"channel": "SMS"})
        session.add(case_run)
        await session.flush()
        online = AgentRun(run_code=f"ONLINE-REPLAY-SRC-{uuid.uuid4().hex[:8]}", run_mode="PRODUCTION", status="SUCCESS", agent_version="A1", input_data={"channel": "WeChat", "query": "装修贷款"}, output_data={"draft": "装修贷款年化 3.6%"})
        session.add(online)
        await session.commit()
        return case_run.id, online.id


async def test_replay_online_and_offline_sources(monkeypatch) -> None:
    _passing_judge(monkeypatch)
    case_run_id, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            source = await session.get(AgentRun, online_id)
            replay, results = await replay_service.replay_agent_run(session, online_id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert (replay.run_mode, replay.source_run_id, replay.agent_version) == ("REPLAY", online_id, "A1")
            assert replay.input_data == source.input_data
            assert {item.metric_name for item in results} == {"marketing_compliance", "content_quality"}
            events = await transcript_service.list_events(session, replay.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert replay.ledger_hash == transcript_service.compute_ledger_hash(events)

            offline = AgentRun(run_code=f"ONLINE-REPLAY-OFF-{uuid.uuid4().hex[:8]}", case_run_id=case_run_id, run_mode="EVALUATION", status="SUCCESS", input_data={"channel": "SMS"}, output_data={"draft": "装修贷款年化 3.6%"})
            session.add(offline)
            await session.commit()
            replay_off, off_results = await replay_service.replay_agent_run(session, offline.id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert replay_off.case_run_id == case_run_id
            assert [item.metric_name for item in off_results] == ["marketing_compliance"]

        with pytest.raises(replay_service.SourceRunNotFoundError):
            async with AsyncSessionLocal() as session:
                await replay_service.replay_agent_run(session, 99999999, StaticAgentRunner({}))
    finally:
        await _cleanup()


async def test_reproduce_results_is_read_only_and_detects_drift(monkeypatch) -> None:
    _passing_judge(monkeypatch)
    _, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            for metric, status, score, evaluator_type in (("marketing_compliance", "PASS", Decimal("1.0000"), "RULE"), ("content_quality", "PASS", Decimal("0.8000"), "LLM")):
                session.add(EvalResult(agent_run_id=online_id, evaluator_name=f"{metric}_{evaluator_type.lower()}_evaluator", evaluator_type=evaluator_type, metric_name=metric, score=score, status=status, evaluator_version="ONLINE-E1"))
            await session.commit()

        async with AsyncSessionLocal() as session:
            report = await replay_service.reproduce_results(session, online_id)
            count = await session.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.agent_run_id == online_id))
            assert report["consistent"] is True and count == 2
            assert all(item["same"] for item in report["items"])

        async with AsyncSessionLocal() as session:
            await session.execute(text("update eval_result set status='FAIL' where agent_run_id=:i and metric_name='marketing_compliance'"), {"i": online_id})
            await session.commit()
        async with AsyncSessionLocal() as session:
            report = await replay_service.reproduce_results(session, online_id)
            assert report["consistent"] is False
            assert {item["metric_name"]: item["same"] for item in report["items"]} == {"marketing_compliance": False, "content_quality": True}
    finally:
        await _cleanup()


async def test_replay_runner_failure_records_failed_run(monkeypatch) -> None:
    _passing_judge(monkeypatch)
    _, online_id = await _result_sets()
    try:
        replay_id = None
        async with AsyncSessionLocal() as session:
            replay, results = await replay_service.replay_agent_run(session, online_id, FailingRunner())
            replay_id = replay.id
            assert (replay.run_mode, replay.status) == ("REPLAY", "FAILED")
            assert "agent exploded" in replay.error_message
            assert results == []
            events = await transcript_service.list_events(session, replay.id)
            assert [event.event_type for event in events] == ["INPUT", "ERROR"]
            assert replay.ledger_hash == transcript_service.compute_ledger_hash(events)
            stored = await session.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.agent_run_id == replay.id))
            assert stored == 0
        # 服务内已提交 FAILED，因此新 session 能直接查到（不依赖调用方再 commit）
        async with AsyncSessionLocal() as session:
            persisted = await session.get(AgentRun, replay_id)
            assert (persisted.run_mode, persisted.status) == ("REPLAY", "FAILED")
            assert "agent exploded" in persisted.error_message
    finally:
        await _cleanup()


async def test_replay_inherits_source_task_config(monkeypatch) -> None:
    """未显式传 config 时，回放继承源运行所属任务的 config_snapshot。"""

    _passing_judge(monkeypatch)
    case_run_id, _ = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            offline = AgentRun(run_code=f"ONLINE-REPLAY-CFG-{uuid.uuid4().hex[:8]}", case_run_id=case_run_id, run_mode="EVALUATION", status="SUCCESS", input_data={"channel": "SMS"}, output_data={"draft": "装修贷款年化 3.6%"})
            session.add(offline)
            await session.commit()
            offline_id = offline.id

        inherited = RecordingRunner()
        async with AsyncSessionLocal() as session:
            await replay_service.replay_agent_run(session, offline_id, inherited)
        assert inherited.configs == [{"variant_index": 2, "agent": {"version": "A1"}}]

        overridden = RecordingRunner()
        async with AsyncSessionLocal() as session:
            await replay_service.replay_agent_run(session, offline_id, overridden, config={"variant_index": 9})
        assert overridden.configs == [{"variant_index": 9}]
    finally:
        await _cleanup()


async def test_replay_survives_ledger_database_error(monkeypatch) -> None:
    """账本写入抛真实数据库错误时，SAVEPOINT 回滚保证外层事务仍可用。"""

    _passing_judge(monkeypatch)
    _, online_id = await _result_sets()

    async def _broken(session, *args, **kwargs):
        # 真实 SQL 错误会污染当前事务，只有 SAVEPOINT 隔离才能让外层继续提交
        await session.execute(text("select 1 / 0"))

    monkeypatch.setattr(replay_service.transcript_service, "append_event", _broken)
    try:
        async with AsyncSessionLocal() as session:
            replay, results = await replay_service.replay_agent_run(
                session, online_id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"})
            )
            await session.flush()
            assert await session.scalar(text("select 1")) == 1
            await session.commit()
            assert (replay.run_mode, replay.status) == ("REPLAY", "SUCCESS")
            assert results
            replay_id = replay.id
        async with AsyncSessionLocal() as session:
            persisted = await session.get(AgentRun, replay_id)
            assert persisted.status == "SUCCESS"
            stored = await session.scalar(
                select(func.count()).select_from(EvalResult).where(EvalResult.agent_run_id == replay_id)
            )
            assert stored == len(results)
    finally:
        await _cleanup()


async def test_replay_rejects_unfinished_source_and_results_without_output() -> None:
    _, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            failed = AgentRun(run_code=f"ONLINE-REPLAY-BAD-{uuid.uuid4().hex[:8]}", run_mode="PRODUCTION", status="FAILED", input_data={"channel": "SMS"}, output_data={"draft": "缴费提醒"})
            empty = AgentRun(run_code=f"ONLINE-REPLAY-NULL-{uuid.uuid4().hex[:8]}", run_mode="PRODUCTION", status="SUCCESS", input_data={"channel": "SMS"})
            session.add_all([failed, empty])
            await session.commit()
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.replay_agent_run(session, failed.id, StaticAgentRunner({}))
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.reproduce_results(session, empty.id)
    finally:
        await _cleanup()


async def test_reproduce_requires_stored_results() -> None:
    _, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.reproduce_results(session, online_id)
    finally:
        await _cleanup()


async def test_replay_requires_specs_and_stored_results() -> None:
    """用例版本无评测规格时，回放与复现都必须拒绝而不是静默返回 0 结果。"""

    run_id = None
    try:
        async with AsyncSessionLocal() as session:
            task = EvalTask(
                task_code=f"REPLAY-TEST-TASK-{uuid.uuid4().hex[:8]}",
                task_name="无规格回放",
                evaluation_mode="OFFLINE",
            )
            case = EvalCase(
                case_code=f"REPLAY-TEST-CASE-{uuid.uuid4().hex[:8]}",
                case_name="无规格用例",
                category="CONTENT_QUALITY",
            )
            session.add_all([task, case])
            await session.flush()
            version = EvalCaseVersion(
                case_id=case.id,
                version=1,
                input_data={"channel": "SMS"},
                evaluation_specs={},
            )
            session.add(version)
            await session.flush()
            case_run = EvalCaseRun(
                task_id=task.id,
                case_version_id=version.id,
                run_status="SUCCESS",
                input_data={"channel": "SMS"},
            )
            session.add(case_run)
            await session.flush()
            run = AgentRun(
                run_code=f"ONLINE-REPLAY-NOSPEC-{uuid.uuid4().hex[:8]}",
                case_run_id=case_run.id,
                run_mode="EVALUATION",
                status="SUCCESS",
                input_data={"channel": "SMS"},
                output_data={"draft": "装修贷款年化 3.6%"},
            )
            session.add(run)
            await session.commit()
            run_id = run.id

        async with AsyncSessionLocal() as session:
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.reproduce_results(session, run_id)
            session.add(
                EvalResult(
                    agent_run_id=run_id,
                    evaluator_name="marketing_compliance_rule_evaluator",
                    evaluator_type="RULE",
                    metric_name="marketing_compliance",
                    score=Decimal("1.0000"),
                    status="PASS",
                    evaluator_version="REPLAY-TEST-E1",
                )
            )
            await session.flush()
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.reproduce_results(session, run_id)
            with pytest.raises(replay_service.RunNotReplayableError):
                await replay_service.replay_agent_run(session, run_id, StaticAgentRunner({}))
    finally:
        await _cleanup()


async def test_replay_survives_ledger_write_failure(monkeypatch) -> None:
    """账本写入故障不能阻断回放：仍创建 REPLAY 运行并返回结果。"""

    _passing_judge(monkeypatch)
    _, online_id = await _result_sets()

    def explode(*args, **kwargs):
        raise RuntimeError("ledger is down")

    monkeypatch.setattr(replay_service.transcript_service, "append_event", explode)
    try:
        async with AsyncSessionLocal() as session:
            replay, results = await replay_service.replay_agent_run(
                session, online_id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"})
            )
            await session.commit()
            assert (replay.run_mode, replay.status) == ("REPLAY", "SUCCESS")
            assert replay.id is not None
            assert results
    finally:
        await _cleanup()
