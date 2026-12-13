import uuid

import pytest
from sqlalchemy import text

from app.agent.runner import StaticAgentRunner
from app.core.database import AsyncSessionLocal
from app.models import EvalCase, EvalCaseRun, EvalCaseVersion, EvalTask
from app.services import execution_service, online_eval_service, transcript_service


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'REPLAY-TEST-TASK-%'"
        case_runs = f"select id from eval_case_run where task_id in ({tasks})"
        runs = f"select id from agent_run where case_run_id in ({case_runs}) or run_code like 'ONLINE-REPLAY-%'"
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs}) or case_run_id in ({case_runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.execute(text(f"delete from eval_case_run where task_id in ({tasks})"))
        await session.execute(text(f"delete from eval_task where id in ({tasks})"))
        await session.execute(text("delete from eval_case where case_code like 'REPLAY-TEST-CASE-%'"))
        await session.commit()


async def _started_case_run() -> tuple[int, int]:
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"REPLAY-TEST-TASK-{uuid.uuid4().hex[:8]}", task_name="账本任务", evaluation_mode="OFFLINE", status="RUNNING")
        case = EvalCase(case_code=f"REPLAY-TEST-CASE-{uuid.uuid4().hex[:8]}", case_name="账本用例", category="CONTENT_QUALITY")
        session.add_all([task, case])
        await session.flush()
        version = EvalCaseVersion(case_id=case.id, version=1, input_data={"channel": "SMS"}, evaluation_specs={"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
        session.add(version)
        await session.flush()
        case_run = EvalCaseRun(task_id=task.id, case_version_id=version.id, run_status="PENDING", input_data={"channel": "SMS"})
        session.add(case_run)
        await session.commit()
        return task.id, case_run.id


async def test_ledger_schema_and_service() -> None:
    try:
        async with AsyncSessionLocal() as session:
            run_id = (await session.execute(text("insert into agent_run (run_code, run_mode, status) values (:c, 'EVALUATION', 'SUCCESS') returning id"), {"c": f"REPLAY-TEST-{uuid.uuid4().hex[:8]}"})).scalar_one()
            await session.execute(text("update agent_run set prompt_hash=:h, prompt_content='p', rag_context='{}'::jsonb, tool_responses='{}'::jsonb where id=:i"), {"h": "1" * 64, "i": run_id})
            await session.commit()
        async with AsyncSessionLocal() as session:
            first = await transcript_service.append_event(session, run_id, "INPUT", {"input_data": {"channel": "SMS"}})
            second = await transcript_service.append_event(session, run_id, "TOOL_CALL", {"name": "product_api"}, tool_name="product_api")
            await session.commit()
        assert (first.sequence, second.sequence) == (1, 2)
        assert first.payload_hash == transcript_service.canonical_payload_hash({"input_data": {"channel": "SMS"}})
        async with AsyncSessionLocal() as session:
            events = await transcript_service.list_events(session, run_id)
            ledger = await transcript_service.finalize_ledger(session, run_id)
            await session.commit()
            assert [event.sequence for event in events] == [1, 2]
            assert ledger == transcript_service.compute_ledger_hash(events)
            assert await session.scalar(text("select ledger_hash from agent_run where id=:i"), {"i": run_id}) == ledger
            with pytest.raises(transcript_service.AgentRunNotFoundError):
                await transcript_service.list_events(session, 99999999)
            with pytest.raises(transcript_service.TranscriptError):
                await transcript_service.append_event(session, run_id, "UNKNOWN", {})
    finally:
        await _cleanup()


async def test_execution_and_online_ingest_write_ledger() -> None:
    task_id, case_run_id = await _started_case_run()
    try:
        async with AsyncSessionLocal() as session:
            case_run, agent_run, results = await execution_service.execute_case_run(session, task_id=task_id, case_run_id=case_run_id, runner=StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert results and case_run.run_status == "SUCCESS"
            events = await transcript_service.list_events(session, agent_run.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert agent_run.ledger_hash == transcript_service.compute_ledger_hash(events)

            run, created = await online_eval_service.ingest_agent_run(session, run_code=f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", input_data={"channel": "WeChat"}, output_data={"draft": "装修贷款年化 3.6%"})
            custom, _ = await online_eval_service.ingest_agent_run(session, run_code=f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", events=[{"event_type": "NODE", "payload": {"node": "rewrite"}, "node_name": "rewrite"}])
            await session.commit()
            assert created is True
        async with AsyncSessionLocal() as session:
            events = await transcript_service.list_events(session, run.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert run.ledger_hash == transcript_service.compute_ledger_hash(events)
            custom_events = await transcript_service.list_events(session, custom.id)
            assert [event.event_type for event in custom_events] == ["NODE"]
    finally:
        await _cleanup()
