import uuid
from types import SimpleNamespace

from sqlalchemy import func, select, text

from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.models import (
    AgentRun,
    EvalIssue,
    EvalIssueAnalysis,
    EvalIssueCase,
    EvalProductSnapshot,
    EvalResult,
)
from app.services import diagnosis_service, transcript_service


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = "select id from agent_run where run_code like 'DIAG-%'"
        statements = [
            "delete from eval_issue where issue_code like 'DIAG-%'",
            f"delete from eval_result where agent_run_id in ({runs})",
            f"delete from agent_run where id in ({runs})",
            "delete from eval_product_snapshot where snapshot_code like 'DIAG-%'",
            "delete from eval_case where case_code like 'DIAG-%' or case_code like 'REGCASE-DIAG-%'",
        ]
        for statement in statements:
            await session.execute(text(statement))
        await session.commit()


async def _seed(
    *,
    severity="MEDIUM",
    metric="marketing_compliance",
    evaluator_type="RULE",
    run_status="SUCCESS",
    error=None,
    details=None,
) -> int:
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
            status=run_status,
            error_message=error,
            input_data={"channel": "SMS", "query": "装修贷"},
            output_data={"draft": "利率3.5% 保证审批通过"},
        )
        session.add_all([snapshot, run])
        await session.flush()
        run.product_snapshot_id = snapshot.id
        result = EvalResult(
            agent_run_id=run.id,
            evaluator_name=f"{metric}_evaluator",
            evaluator_type=evaluator_type,
            metric_name=metric,
            score=0,
            status="FAIL",
            details=details
            or {"evaluator": "rule", "matched_content": ["保证审批通过"], "risk_level": "HIGH"},
        )
        session.add(result)
        await session.flush()
        issue = EvalIssue(
            issue_code=f"DIAG-{suffix}",
            title="违规文案未拦截",
            business_issue_type="MARKETING_COMPLIANCE",
            severity=severity,
            source_run_id=run.id,
            source_eval_result_id=result.id,
        )
        session.add(issue)
        await session.commit()
        return issue.id


async def test_rule_diagnosis_and_llm_refinement(monkeypatch) -> None:
    high_id = await _seed(severity="HIGH")
    low_id = await _seed(
        metric="persona_match",
        evaluator_type="LLM",
        run_status="FAILED",
        error="upstream timeout",
        details={"evaluator": "llm", "reason": "跑题"},
    )
    monkeypatch.setattr(diagnosis_service, "settings", SimpleNamespace(LLM_API_KEY="test-key"))
    try:
        async with AsyncSessionLocal() as session:
            high = await diagnosis_service.diagnose_issue(session, high_id, use_llm=False)
            low = await diagnosis_service.diagnose_issue(session, low_id, use_llm=False)
            issue, analysis = await session.get(EvalIssue, high_id), (
                await session.execute(
                    select(EvalIssueAnalysis).where(EvalIssueAnalysis.issue_id == high_id)
                )
            ).scalars().first()
        assert high["analysis_method"] == "RULE" and high["required_manual_review"] is True and high["confirmed_cause"] is None and high["evidence_count"] >= 3
        assert [item["cause"] for item in high["candidates"]][:2] == ["PROMPT_ERROR", "COMPLIANCE_RULE_ERROR"]
        assert issue.status == "ANALYZING" and issue.confirmed_root_cause is None and analysis.candidate_causes["candidates"][0]["cause"] == "PROMPT_ERROR"
        assert low["confirmed_cause"] == "AGENT_EXECUTION_ERROR" and low["required_manual_review"] is False

        async def judge(**kwargs):
            if judge.error:
                raise judge.error
            return judge.verdict

        judge.verdict, judge.error = llm_judge.JudgeVerdict(status="FAIL", score=None, reason="词表缺失", raw={"cause": "COMPLIANCE_RULE_ERROR", "confidence": 0.92, "reason": "词表缺失"}), None
        monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: SimpleNamespace(judge=judge))
        async with AsyncSessionLocal() as session:
            report = await diagnosis_service.diagnose_issue(session, high_id)
        assert report["analysis_method"] == "HYBRID" and report["required_manual_review"] is True and report["candidates"][0]["source"] == "HYBRID"
        assert (report["candidates"][0]["cause"], report["candidates"][0]["confidence"]) == ("COMPLIANCE_RULE_ERROR", 0.92)
        judge.error = llm_judge.JudgeError("boom")
        async with AsyncSessionLocal() as session:
            fallback = await diagnosis_service.diagnose_issue(session, high_id)
        assert fallback["analysis_method"] == "RULE" and [item["source"] for item in fallback["candidates"]] == ["RULE", "RULE"]
        judge.error = RuntimeError("response shape broken")
        async with AsyncSessionLocal() as session:
            broken = await diagnosis_service.diagnose_issue(session, high_id)
        assert broken["analysis_method"] == "RULE" and broken["candidates"] == fallback["candidates"]
    finally:
        await _cleanup()


async def test_event_ledger_failure_degrades_without_poisoning_transaction(monkeypatch) -> None:
    issue_id = await _seed()

    async def broken_list_events(session, agent_run_id, **kwargs):
        await session.execute(text("select * from agent_event_missing_table"))

    monkeypatch.setattr(transcript_service, "list_events", broken_list_events)
    try:
        async with AsyncSessionLocal() as session:
            report = await diagnosis_service.diagnose_issue(session, issue_id, use_llm=False)
            await session.commit()
        assert report["analysis_id"] is not None and report["candidates"]
        assert report["evidence_count"] >= 2
    finally:
        await _cleanup()


async def test_regression_case_generation_is_idempotent() -> None:
    issue_id = await _seed(severity="HIGH")
    try:
        async with AsyncSessionLocal() as session:
            case, version = await diagnosis_service.create_regression_case_from_issue(session, issue_id)
            await session.commit()
            first_id, first_version = case.id, version.id
        async with AsyncSessionLocal() as session:
            again, again_version = await diagnosis_service.create_regression_case_from_issue(session, issue_id)
            await session.commit()
            link_count = await session.scalar(
                select(func.count())
                .select_from(EvalIssueCase)
                .where(EvalIssueCase.issue_id == issue_id)
            )
        assert (case.category, version.source, version.approval_status, version.version) == (
            "MARKETING_COMPLIANCE",
            "GENERATED",
            "APPROVED",
            1,
        )
        assert version.expected_facts == {"interest_rate": "3.5%"}
        assert version.input_data == {"channel": "SMS", "query": "装修贷"}
        assert (again.id, again_version.id, link_count) == (first_id, first_version, 1)
    finally:
        await _cleanup()
