# 自动根因分析与回归用例自动生成实施计划
> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
**Goal:** 对已沉淀的 `EvalIssue` 自动做规则 + LLM 辅助根因归因并落库，同时把问题一键转成可回归执行的用例。
**Architecture:** 新增 `diagnosis_service`：先基于 EvalResult/AgentRun/产品快照/可选事件做确定性规则归因，再用 LLM 在候选集合内复核；高风险只记录分析、不写 `confirmed_cause`，低风险单候选高置信度才自动确认。回归用例从源运行与失败结果反推输入、预期事实与评测规格，复用 `case_service` 建用例、`issue_service.link_case` 建关联，返回已有用例保证幂等。API 挂在 `/issues` 下，CLI 增加 `diagnose` 与 `case-from-issue`。
**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.x async、asyncpg、Alembic、PostgreSQL、pytest（asyncio_mode=auto、session 级 event loop）。
## Global Constraints
- Windows PowerShell 5；测试 `.\.venv\Scripts\python.exe -m pytest -q`；迁移 `.\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "..."` + `upgrade head`（最新 `5c9a1f7b2d40`，本计划**不新增迁移**）；模型在 `app/models/*.py`（`Base` 来自 `app/core/database.py`），服务首参 `AsyncSession`，业务异常继承 `ValueError`；API 用 `HTTPException`（404 不存在 / 409 状态冲突 / 400 参数错误）。
- CLI 退出码 `EXIT_PASSED = 0`、`EXIT_ERROR = 1`；测试必须自清理，前缀：issue `DIAG-`、case `REGCASE-`、run `DIAG-RUN-`、snapshot `DIAG-SNAP-`、task `DIAG-TASK-`、case `DIAG-CASE-`；teardown 用原生 SQL 按前缀删 `eval_issue` → `eval_result` → `agent_run` → `eval_case_run` → `eval_task` → `eval_product_snapshot` → `eval_case`。
- 测试用 `httpx.ASGITransport + AsyncClient`；LLM 用 `monkeypatch.setattr(llm_judge, "get_llm_judge", ...)` 注入；`use_llm=False` 或 `LLM_API_KEY` 为空时绝不发起网络请求。
- 可选读取「Transcript Ledger」计划的 `transcript_service.list_events` 与 `agent_event`：必须 `try/except ImportError` + 读取失败降级为空事件，测试不得假设该计划已执行。
- 规则归因必须确定性、LLM 只能在候选集合内收敛，不得新增集合外根因；LLM 失败不得抛异常。
## File Structure
**新建：** `app/services/diagnosis_service.py`、`app/schemas/diagnosis.py`、`tests/test_diagnosis_service.py`、`tests/test_diagnosis_api.py`；**修改：** `app/api/issues.py`（diagnose / regression-case 接口）、`app/cli.py`（`diagnose`、`case-from-issue`）。
---
### Task 1: 规则归因 + LLM 辅助归因
**Files:** Create `app/services/diagnosis_service.py`；Test `tests/test_diagnosis_service.py`。
**Interfaces:** Consumes `issue_service.get_issue/list_evidence/add_analysis`、`EvalResult`、`AgentRun`、`EvalProductSnapshot`、`settings`、`llm_judge`。Produces `DiagnosisError(ValueError)`、`IssueNotDiagnosableError(DiagnosisError)`、`async diagnose_issue(session, issue_id: int, *, use_llm: bool = True) -> dict`（键 `issue_id/analysis_id/analysis_method/candidates/confirmed_cause/required_manual_review/evidence_count`，候选元素 `{"cause","confidence","reason","source"}`）、`_high_risk(issue, candidates) -> bool`、`_rule_candidates(issue, results, run, snapshot, events) -> list[dict]`。
- [ ] **Step 1: 写失败测试**
```python
# tests/test_diagnosis_service.py
import uuid
from types import SimpleNamespace
from sqlalchemy import select, text
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.models import AgentRun, EvalIssue, EvalIssueAnalysis, EvalProductSnapshot, EvalResult
from app.services import diagnosis_service
async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = "select id from agent_run where run_code like 'DIAG-%'"
        statements = ["delete from eval_issue where issue_code like 'DIAG-%'", f"delete from eval_result where agent_run_id in ({runs})", f"delete from agent_run where id in ({runs})", "delete from eval_product_snapshot where snapshot_code like 'DIAG-%'", "delete from eval_case where case_code like 'DIAG-%' or case_code like 'REGCASE-%'"]
        for statement in statements: await session.execute(text(statement))
        await session.commit()
async def _seed(*, severity="MEDIUM", metric="marketing_compliance", evaluator_type="RULE", run_status="SUCCESS", error=None, details=None) -> int:
    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        snapshot = EvalProductSnapshot(snapshot_code=f"DIAG-SNAP-{suffix}", product_code="P1", product_data={"interest_rate": "3.5%"}, data_hash="d" * 8)
        run = AgentRun(run_code=f"DIAG-RUN-{suffix}", run_mode="EVALUATION", status=run_status, error_message=error, input_data={"channel": "SMS", "query": "装修贷"}, output_data={"draft": "利率3.5% 保证审批通过"})
        session.add_all([snapshot, run]); await session.flush(); run.product_snapshot_id = snapshot.id
        result = EvalResult(agent_run_id=run.id, evaluator_name=f"{metric}_evaluator", evaluator_type=evaluator_type, metric_name=metric, score=0, status="FAIL", details=details or {"evaluator": "rule", "matched_content": ["保证审批通过"], "risk_level": "HIGH"})
        session.add(result); await session.flush()
        issue = EvalIssue(issue_code=f"DIAG-{suffix}", title="违规文案未拦截", business_issue_type="MARKETING_COMPLIANCE", severity=severity, source_run_id=run.id, source_eval_result_id=result.id)
        session.add(issue); await session.commit(); return issue.id
async def test_rule_diagnosis_and_llm_refinement(monkeypatch) -> None:
    high_id = await _seed(severity="HIGH")
    low_id = await _seed(metric="persona_match", evaluator_type="LLM", run_status="FAILED", error="upstream timeout", details={"evaluator": "llm", "reason": "跑题"})
    monkeypatch.setattr(diagnosis_service, "settings", SimpleNamespace(LLM_API_KEY="test-key"))
    try:
        async with AsyncSessionLocal() as session:
            high = await diagnosis_service.diagnose_issue(session, high_id, use_llm=False)
            low = await diagnosis_service.diagnose_issue(session, low_id, use_llm=False)
            issue, analysis = await session.get(EvalIssue, high_id), (await session.execute(select(EvalIssueAnalysis).where(EvalIssueAnalysis.issue_id == high_id))).scalars().first()
        assert high["analysis_method"] == "RULE" and high["required_manual_review"] is True and high["confirmed_cause"] is None and high["evidence_count"] >= 3
        assert [item["cause"] for item in high["candidates"]][:2] == ["PROMPT_ERROR", "COMPLIANCE_RULE_ERROR"]
        assert issue.status == "ANALYZING" and issue.confirmed_root_cause is None and analysis.candidate_causes["candidates"][0]["cause"] == "PROMPT_ERROR"
        assert low["confirmed_cause"] == "AGENT_EXECUTION_ERROR" and low["required_manual_review"] is False
        async def judge(**kwargs):
            if judge.error: raise judge.error
            return judge.verdict
        judge.verdict, judge.error = llm_judge.JudgeVerdict(status="FAIL", score=None, reason="词表缺失", raw={"cause": "COMPLIANCE_RULE_ERROR", "confidence": 0.92, "reason": "词表缺失"}), None
        monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: SimpleNamespace(judge=judge))
        async with AsyncSessionLocal() as session: report = await diagnosis_service.diagnose_issue(session, high_id)
        assert report["analysis_method"] == "HYBRID" and report["required_manual_review"] is True and report["candidates"][0]["source"] == "HYBRID"
        assert (report["candidates"][0]["cause"], report["candidates"][0]["confidence"]) == ("COMPLIANCE_RULE_ERROR", 0.92)
        judge.error = llm_judge.JudgeError("boom")
        async with AsyncSessionLocal() as session: fallback = await diagnosis_service.diagnose_issue(session, high_id)
        assert fallback["analysis_method"] == "RULE" and [item["source"] for item in fallback["candidates"]] == ["RULE", "RULE"]
    finally:
        await _cleanup()
```
- [ ] **Step 2: 运行确认失败**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_service.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.diagnosis_service'`。
- [ ] **Step 3: 最小实现**
```python
# app/services/diagnosis_service.py
"""问题自动根因分析与回归用例自动生成：规则先跑，LLM 只做候选内复核，事件账本缺失时降级。"""
import json
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.evaluation import llm_judge
from app.evaluation.evaluators import DEFAULT_RUBRICS
from app.models import AgentRun, EvalCase, EvalCaseRun, EvalCaseVersion, EvalIssue, EvalIssueCase, EvalProductSnapshot, EvalResult
from app.services import case_service, issue_service
HIGH_SEVERITIES, LLM_METRIC = ("HIGH", "CRITICAL"), "issue_root_cause"
CATEGORY_BY_BUSINESS_TYPE = {"MARKETING_COMPLIANCE": "MARKETING_COMPLIANCE", "PRODUCT_INFORMATION_ERROR": "PRODUCT_ACCURACY", "AGENT_EXECUTION_ERROR": "AGENT_EXECUTION", "CONTENT_QUALITY": "CONTENT_QUALITY", "PERSONA_MISMATCH": "CONTENT_QUALITY", "SELLING_POINT_MISSING": "CONTENT_QUALITY", "CHANNEL_MISMATCH": "CONTENT_QUALITY"}
class DiagnosisError(ValueError): """归因/回归用例生成的业务规则错误，API 层据此映射为 4xx。"""
class IssueNotDiagnosableError(DiagnosisError): pass
def _detail_slices(details: dict | None) -> list[dict]:
    if not isinstance(details, dict): return []
    return [details, *[details[key] for key in ("rule", "llm") if isinstance(details.get(key), dict)]]
def _add(candidates: list[dict], cause: str, confidence: float, reason: str) -> None:
    confidence = round(max(0.0, min(confidence, 1.0)), 4)
    for item in candidates:
        if item["cause"] == cause:
            if confidence > item["confidence"]: item.update(confidence=confidence, reason=reason)
            return
    candidates.append({"cause": cause, "confidence": confidence, "reason": reason, "source": "RULE"})
def _rule_candidates(issue, results, run, snapshot, events) -> list[dict]:
    candidates: list[dict] = []
    failed = [item for item in results if item.status in ("FAIL", "ERROR")]
    metrics = {item.metric_name for item in failed}
    slices = [detail for item in failed for detail in _detail_slices(item.details)]
    matched = [word for detail in slices for word in (detail.get("matched_content") or [])]
    missing: dict = {}
    for detail in slices:
        for field, payload in (detail.get("missing") or {}).items(): missing[field] = payload.get("expected") if isinstance(payload, dict) else payload
    over_length = any(isinstance(d.get("length"), int) and isinstance(d.get("max_chars"), int) and d["length"] > d["max_chars"] for d in slices)
    if any(item.status == "ERROR" for item in results): _add(candidates, "EVALUATOR_ERROR", 0.9, "评测器执行返回 ERROR，先排除评测器自身问题")
    if run is not None and (run.status != "SUCCESS" or run.error_message): _add(candidates, "AGENT_EXECUTION_ERROR", 0.95, f"Agent 运行状态 {run.status}：{run.error_message or '无错误信息'}")
    elif run is not None and not (run.output_data or {}): _add(candidates, "AGENT_EXECUTION_ERROR", 0.85, "Agent 运行成功但没有输出内容")
    if matched or "marketing_compliance" in metrics:
        _add(candidates, "PROMPT_ERROR", 0.8, f"文案命中违规词 {matched}，提示词缺少合规约束"); _add(candidates, "COMPLIANCE_RULE_ERROR", 0.55, "合规词表或规则可能未覆盖该表达")
    if missing or "product_accuracy" in metrics:
        snapshot_data = (snapshot.product_data if snapshot is not None else {}) or {}
        data_confidence = 0.85 if missing and not any(str(v) in str(snapshot_data) for v in missing.values()) else 0.65
        retrieval = [item for item in events if getattr(item, "event_type", None) == "RETRIEVAL"]
        retrieval_text = " ".join(str(getattr(item, "payload", "")) for item in retrieval)
        retrieval_confidence = 0.8 if retrieval and missing and not all(str(v) in retrieval_text for v in missing.values()) else 0.5
        _add(candidates, "DATA_ERROR", data_confidence, f"产品事实缺失或不一致：{sorted(missing)}"); _add(candidates, "RETRIEVAL_ERROR", retrieval_confidence, "检索上下文未提供或未命中预期产品事实")
    if over_length or "sms_length" in metrics:
        _add(candidates, "PROMPT_ERROR", 0.7, "文案长度超出渠道限制，提示词未约束长度"); _add(candidates, "CHANNEL_MISMATCH", 0.6, "渠道长度约束与生成策略不匹配")
    if not candidates:
        if any(item.evaluator_type == "LLM" for item in failed): _add(candidates, "MODEL_GENERATION_ERROR", 0.5, "LLM 评测未通过且没有更强的规则证据")
        else: _add(candidates, "TEST_CASE_ERROR", 0.4, "未识别出明确技术根因，需复核用例预期")
    return sorted(candidates, key=lambda item: item["confidence"], reverse=True)
def _high_risk(issue: EvalIssue, candidates: list[dict]) -> bool:
    return issue.severity in HIGH_SEVERITIES or any(item["cause"] == "EVALUATOR_ERROR" and item["confidence"] < 0.6 for item in candidates)
async def _related_results(session: AsyncSession, issue: EvalIssue) -> list[EvalResult]:
    conditions = []
    if issue.source_run_id: conditions.append(EvalResult.agent_run_id == issue.source_run_id)
    if issue.source_case_run_id: conditions.append(EvalResult.case_run_id == issue.source_case_run_id)
    if issue.source_eval_result_id: conditions.append(EvalResult.id == issue.source_eval_result_id)
    if not conditions: return []
    return list((await session.execute(select(EvalResult).where(or_(*conditions)).order_by(EvalResult.id))).scalars().all())
async def _source_run(session: AsyncSession, issue: EvalIssue, results: list[EvalResult]) -> AgentRun | None:
    if issue.source_run_id: return await session.get(AgentRun, issue.source_run_id)
    for item in results:
        if item.agent_run_id:
            run = await session.get(AgentRun, item.agent_run_id)
            if run is not None: return run
    if issue.source_case_run_id: return await session.scalar(select(AgentRun).where(AgentRun.case_run_id == issue.source_case_run_id).order_by(AgentRun.id.desc()).limit(1))
    return None
async def _load_snapshot(session: AsyncSession, run: AgentRun | None) -> EvalProductSnapshot | None:
    if run is None or run.product_snapshot_id is None: return None
    return await session.get(EvalProductSnapshot, run.product_snapshot_id)
async def _load_events(session: AsyncSession, agent_run_id: int | None) -> list:
    if agent_run_id is None: return []
    try: from app.services import transcript_service
    except ImportError: return []
    try: return await transcript_service.list_events(session, agent_run_id)
    except Exception:  # noqa: BLE001 事件表未迁移或读取失败时降级为无事件归因
        return []
async def _llm_refine(issue: EvalIssue, candidates: list[dict], evidence: dict) -> list[dict] | None:
    if not settings.LLM_API_KEY: return None
    options = ", ".join(item["cause"] for item in candidates)
    rubric = ("你在做营销文案 Agent 质量问题的根因归因。" f"业务问题类型：{issue.business_issue_type}；现象：{issue.title}。" f"只能从这些候选根因中选择：{options}。" "只输出 JSON：{\"cause\": \"...\", \"confidence\": 0~1, \"reason\": \"...\"}。" f"证据：{json.dumps(evidence, ensure_ascii=False, default=str)}")
    try:
        verdict = await llm_judge.get_llm_judge().judge(metric=LLM_METRIC, rubric=rubric, copy_text=json.dumps(evidence.get("agent_run") or {}, ensure_ascii=False, default=str), expected={"candidates": [item["cause"] for item in candidates]}, product_data=evidence.get("product_snapshot") or {})
    except llm_judge.JudgeError:
        return None
    raw, allowed = verdict.raw or {}, [item["cause"] for item in candidates]
    cause, raw_confidence = raw.get("cause") if raw.get("cause") in allowed else candidates[0]["cause"], raw.get("confidence", verdict.score)
    try: confidence = round(max(0.0, min(float(raw_confidence) if raw_confidence is not None else candidates[0]["confidence"], 1.0)), 4)
    except (TypeError, ValueError): confidence = candidates[0]["confidence"]
    reason = str(raw.get("reason") or verdict.reason or candidates[0]["reason"])
    merged = [{**item, "confidence": max(item["confidence"], confidence), "reason": reason, "source": "HYBRID"} if item["cause"] == cause else item for item in candidates]
    return sorted(merged, key=lambda item: item["confidence"], reverse=True)
async def diagnose_issue(session: AsyncSession, issue_id: int, *, use_llm: bool = True) -> dict:
    issue = await issue_service.get_issue(session, issue_id)
    results = await _related_results(session, issue); run = await _source_run(session, issue, results)
    snapshot, events = await _load_snapshot(session, run), await _load_events(session, run.id if run is not None else None)
    candidates = _rule_candidates(issue, results, run, snapshot, events)
    evidence = {"business_issue_type": issue.business_issue_type, "severity": issue.severity, "issue_title": issue.title,
                "results": [{"metric": item.metric_name, "status": item.status, "details": item.details} for item in results],
                "agent_run": None if run is None else {"status": run.status, "error_message": run.error_message, "input_data": run.input_data, "output_data": run.output_data, "trace_id": run.trace_id},
                "product_snapshot": None if snapshot is None else snapshot.product_data,
                "events": [{"event_type": getattr(item, "event_type", None), "payload": getattr(item, "payload", None)} for item in events]}
    method = "RULE"
    if use_llm:
        refined = await _llm_refine(issue, candidates, evidence)
        if refined is not None: candidates, method = refined, "HYBRID"
    top = candidates[0]
    required_manual_review = _high_risk(issue, candidates)
    confirmed = top["cause"] if not required_manual_review and len(candidates) == 1 and top["confidence"] >= 0.8 else None
    summary = f"{method} 归因，首选 {top['cause']}，候选 {len(candidates)} 个" + ("；高风险，需人工确认" if required_manual_review else "")
    analysis = await issue_service.add_analysis(session, issue_id, analysis_summary=summary, candidate_causes=candidates, analysis_method=method, confidence=top["confidence"], confirmed_cause=confirmed)
    evidence_count = len(await issue_service.list_evidence(session, issue_id)) + len(results) + sum(1 for item in (run, snapshot) if item is not None) + len(events)
    return {"issue_id": issue_id, "analysis_id": analysis.id, "analysis_method": method, "candidates": candidates, "confirmed_cause": confirmed, "required_manual_review": required_manual_review, "evidence_count": evidence_count}
```
- [ ] **Step 4: 运行测试**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_service.py -q` → Expected: 1 passed。
- [ ] **Step 5: 提交**
```powershell
git add app/services/diagnosis_service.py tests/test_diagnosis_service.py
git commit -m "feat: add rule-first issue root cause diagnosis with optional llm refinement"
```
### Task 2: 回归用例自动生成与幂等
**Files:** Modify `app/services/diagnosis_service.py`；Test `tests/test_diagnosis_service.py`（补充 `func` 与 `EvalIssueCase` 导入）。
**Interfaces:** Consumes Task 1 的 `_related_results`、`_source_run`、`_load_snapshot`、`_detail_slices`、`CATEGORY_BY_BUSINESS_TYPE`。Produces `async create_regression_case_from_issue(session, issue_id: int, *, case_code: str | None = None, tags: list[str] | None = None) -> tuple[EvalCase, EvalCaseVersion]`；已存在 `REGRESSION_CASE` 关联时直接返回已有用例与版本。
- [ ] **Step 1: 写失败测试（追加到 `tests/test_diagnosis_service.py`）**
```python
async def test_regression_case_generation_is_idempotent() -> None:
    issue_id = await _seed(severity="HIGH")
    try:
        async with AsyncSessionLocal() as session:
            case, version = await diagnosis_service.create_regression_case_from_issue(session, issue_id); await session.commit()
            first_id, first_version = case.id, version.id
        async with AsyncSessionLocal() as session:
            again, again_version = await diagnosis_service.create_regression_case_from_issue(session, issue_id); await session.commit()
            link_count = await session.scalar(select(func.count()).select_from(EvalIssueCase).where(EvalIssueCase.issue_id == issue_id))
        assert (case.category, version.source, version.approval_status, version.version) == ("MARKETING_COMPLIANCE", "GENERATED", "APPROVED", 1)
        assert version.expected_facts == {"interest_rate": "3.5%"} and version.input_data == {"channel": "SMS", "query": "装修贷"} and (again.id, again_version.id, link_count) == (first_id, first_version, 1)
    finally:
        await _cleanup()
```
- [ ] **Step 2: 运行确认失败**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_service.py -q`
Expected: FAIL，`AttributeError: module 'app.services.diagnosis_service' has no attribute 'create_regression_case_from_issue'`。
- [ ] **Step 3: 最小实现（追加到 `app/services/diagnosis_service.py`）**
```python
async def _case_version_for_run(session: AsyncSession, run: AgentRun | None) -> EvalCaseVersion | None:
    if run is None or run.case_run_id is None: return None
    case_run = await session.get(EvalCaseRun, run.case_run_id)
    return None if case_run is None else await session.get(EvalCaseVersion, case_run.case_version_id)
def _expected_facts_from_details(failed: list[EvalResult], snapshot_data: dict) -> dict:
    facts: dict = {}
    for result in failed:
        for detail in _detail_slices(result.details):
            facts.update({field: payload.get("expected") if isinstance(payload, dict) else payload for field, payload in (detail.get("missing") or {}).items()})
            facts.update({field: snapshot_data[field] for field in detail.get("checked") or [] if field not in facts and field in snapshot_data})
    return facts
async def _build_expected_facts(session: AsyncSession, run: AgentRun, failed: list[EvalResult], snapshot: EvalProductSnapshot | None) -> dict:
    snapshot_data, facts = (snapshot.product_data if snapshot is not None else {}) or {}, _expected_facts_from_details(failed, snapshot_data)
    if facts: return facts
    case_version = await _case_version_for_run(session, run)
    if case_version is not None and case_version.expected_facts: return dict(case_version.expected_facts)
    return {key: value for key, value in snapshot_data.items() if isinstance(value, (str, int, float))}
def _spec_for_result(result: EvalResult, expected_facts: dict) -> dict:
    metric = result.metric_name
    details = _detail_slices(result.details)
    rubric = next((detail.get("rubric") for detail in details if detail.get("rubric")), None)
    max_chars = next((detail.get("max_chars") for detail in details if detail.get("max_chars")), None)
    if metric == "marketing_compliance": return {metric: {"enabled": True, "evaluator": "rule", "checks": ["forbidden_words"]}}
    if metric == "product_accuracy": return {metric: {"enabled": True, "evaluator": "rule", "checks": list(expected_facts) or ["interest_rate"]}}
    if metric == "sms_length": return {metric: {"enabled": True, "evaluator": "rule", "config": {"max_chars": int(max_chars or 70)}}}
    return {metric: {"enabled": True, "evaluator": "rule_and_llm", "rubric": rubric or DEFAULT_RUBRICS.get(metric) or f"判断输出是否满足指标：{metric}"}}
async def _build_specs(session: AsyncSession, run: AgentRun, failed: list[EvalResult], expected_facts: dict) -> dict:
    specs: dict = {}
    for result in failed: specs.update(_spec_for_result(result, expected_facts))
    if specs: return specs
    case_version = await _case_version_for_run(session, run)
    if case_version is not None and case_version.evaluation_specs: return dict(case_version.evaluation_specs)
    return {"marketing_compliance": {"enabled": True, "evaluator": "rule", "checks": ["forbidden_words"]}}
async def create_regression_case_from_issue(session: AsyncSession, issue_id: int, *, case_code: str | None = None, tags: list[str] | None = None) -> tuple[EvalCase, EvalCaseVersion]:
    issue = await issue_service.get_issue(session, issue_id)
    existing = await session.scalar(select(EvalIssueCase).where(EvalIssueCase.issue_id == issue_id, EvalIssueCase.relation_type == "REGRESSION_CASE").order_by(EvalIssueCase.id).limit(1))
    if existing is not None:
        case, version = await case_service.get_case(session, existing.case_id), await session.get(EvalCaseVersion, existing.case_version_id) if existing.case_version_id else None
        version = version or await session.scalar(select(EvalCaseVersion).where(EvalCaseVersion.case_id == case.id).order_by(EvalCaseVersion.version.desc()).limit(1))
        if version is None: raise IssueNotDiagnosableError(f"regression case {case.id} has no version")
        return case, version
    results = await _related_results(session, issue); run = await _source_run(session, issue, results)
    if run is None: raise IssueNotDiagnosableError(f"issue {issue_id} has no source agent run to build regression case")
    failed, snapshot = [item for item in results if item.status in ("FAIL", "ERROR")], await _load_snapshot(session, run)
    expected_facts = await _build_expected_facts(session, run, failed, snapshot)
    specs = await _build_specs(session, run, failed, expected_facts)
    case = await case_service.create_case(session, case_code=case_code or f"REGCASE-{issue.issue_code}", case_name=f"回归：{issue.title}"[:128], category=CATEGORY_BY_BUSINESS_TYPE.get(issue.business_issue_type, "CONTENT_QUALITY"))
    version = await case_service.create_version(session, case.id, version=1, input_data=dict(run.input_data or {}), expected_facts=expected_facts or None, evaluation_specs=specs, product_snapshot_id=run.product_snapshot_id, source="GENERATED", created_by="diagnosis_service")
    version.approval_status = "APPROVED"
    for tag in dict.fromkeys(["regression", issue.issue_code, *(tags or [])]):
        if tag: await case_service.add_tag(session, case.id, tag)
    await issue_service.link_case(session, issue_id, case_id=case.id, relation_type="REGRESSION_CASE", case_version_id=version.id)
    await session.flush()
    return case, version
```
- [ ] **Step 4: 运行测试**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_service.py -q` → Expected: 2 passed。
- [ ] **Step 5: 提交**
```powershell
git add app/services/diagnosis_service.py tests/test_diagnosis_service.py
git commit -m "feat: generate regression cases from issues idempotently"
```
### Task 3: 诊断/回归用例 API 与 CLI
**Files:** Create `app/schemas/diagnosis.py`；Modify `app/api/issues.py`、`app/cli.py`；Test `tests/test_diagnosis_api.py`。
**Interfaces:** Consumes `diagnosis_service.diagnose_issue/create_regression_case_from_issue`、`case_service.list_tags`、`IssueNotFoundError`。Produces `POST /issues/{issue_id}/diagnose`（body 可选 `{"use_llm": bool}`，默认 true）→ 200 `DiagnosisRead`；`POST /issues/{issue_id}/regression-case`（body 可选 `{"case_code": str|null, "tags": [str]|null}`）→ 201 `RegressionCaseRead`；CLI `diagnose --issue-id N [--no-llm] [--json]`、`case-from-issue --issue-id N [--case-code CODE] [--json]`，成功 0、业务错误 1。
- [ ] **Step 1: 写失败测试**
```python
# tests/test_diagnosis_api.py
import json, pytest, uuid
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from app.cli import EXIT_ERROR, EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentRun, EvalIssue, EvalProductSnapshot, EvalResult
async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = "select id from agent_run where run_code like 'DIAG-%'"
        statements = ["delete from eval_issue where issue_code like 'DIAG-%'", f"delete from eval_result where agent_run_id in ({runs})", f"delete from agent_run where id in ({runs})", "delete from eval_product_snapshot where snapshot_code like 'DIAG-%'", "delete from eval_case where case_code like 'REGCASE-%'"]
        for statement in statements: await session.execute(text(statement))
        await session.commit()
async def _seed() -> int:
    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        snapshot = EvalProductSnapshot(snapshot_code=f"DIAG-SNAP-{suffix}", product_code="P1", product_data={"interest_rate": "3.5%"}, data_hash="d" * 8)
        run = AgentRun(run_code=f"DIAG-RUN-{suffix}", run_mode="EVALUATION", status="SUCCESS", input_data={"channel": "SMS"}, output_data={"draft": "利率3.5% 保证审批通过"})
        session.add_all([snapshot, run]); await session.flush(); run.product_snapshot_id = snapshot.id
        result = EvalResult(agent_run_id=run.id, evaluator_name="marketing_compliance_rule_evaluator", evaluator_type="RULE", metric_name="marketing_compliance", score=0, status="FAIL", details={"evaluator": "rule", "matched_content": ["保证审批通过"], "risk_level": "HIGH"})
        session.add(result); await session.flush()
        issue = EvalIssue(issue_code=f"DIAG-{suffix}", title="违规文案未拦截", business_issue_type="MARKETING_COMPLIANCE", severity="HIGH", source_run_id=run.id, source_eval_result_id=result.id)
        session.add(issue); await session.commit(); return issue.id
@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client: yield async_client
    app.dependency_overrides.clear(); await _cleanup()
async def test_diagnose_regression_case_and_cli(client, capsys) -> None:
    issue_id = await _seed()
    resp = await client.post(f"/issues/{issue_id}/diagnose", json={"use_llm": False}); assert resp.status_code == 200; body = resp.json()
    assert body["analysis_method"] == "RULE" and body["required_manual_review"] is True and body["candidates"][0]["cause"] == "PROMPT_ERROR"
    assert len((await client.get(f"/issues/{issue_id}/analyses")).json()) == 1
    first = await client.post(f"/issues/{issue_id}/regression-case", json={"tags": ["smoke"]}); assert first.status_code == 201; payload = first.json()
    assert payload["case_code"].startswith("REGCASE-") and payload["version"] == 1 and {"regression", "smoke"} <= set(payload["tags"])
    second = await client.post(f"/issues/{issue_id}/regression-case", json={}); assert second.status_code == 201 and second.json()["case_id"] == payload["case_id"]
    assert (await client.post("/issues/99999999/diagnose", json={"use_llm": False})).status_code == 404
    assert await async_main(["diagnose", "--issue-id", str(issue_id), "--no-llm", "--json"]) == EXIT_PASSED; report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["issue_id"] == issue_id and report["analysis_method"] == "RULE"
    assert await async_main(["case-from-issue", "--issue-id", str(issue_id), "--json"]) == EXIT_PASSED
    cli_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert cli_payload["case_code"].startswith("REGCASE-") and cli_payload["version"] == 1
    assert await async_main(["diagnose", "--issue-id", "99999999", "--no-llm", "--json"]) == EXIT_ERROR
```
- [ ] **Step 2: 运行确认失败**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_api.py -q` → Expected: FAIL，`404`（diagnose 路由不存在）。
- [ ] **Step 3: 最小实现**
新建 `app/schemas/diagnosis.py`：
```python
from pydantic import BaseModel, Field
class DiagnoseRequest(BaseModel): use_llm: bool = True
class CandidateCause(BaseModel): cause: str; confidence: float; reason: str | None = None; source: str | None = None
class DiagnosisRead(BaseModel): issue_id: int; analysis_id: int; analysis_method: str; candidates: list[CandidateCause]; confirmed_cause: str | None; required_manual_review: bool; evidence_count: int
class RegressionCaseRequest(BaseModel): case_code: str | None = Field(default=None, min_length=1, max_length=64); tags: list[str] | None = None
class RegressionCaseRead(BaseModel): issue_id: int; case_id: int; case_code: str; case_name: str; category: str; case_version_id: int; version: int; tags: list[str]
```
`app/api/issues.py`：import 增加 `from app.schemas.diagnosis import DiagnoseRequest, DiagnosisRead, RegressionCaseRead, RegressionCaseRequest` 与 `from app.services import case_service, diagnosis_service`，末尾追加：
```python
@router.post("/{issue_id}/diagnose", response_model=DiagnosisRead)
async def diagnose_issue(issue_id: int, payload: DiagnoseRequest | None = None, db: AsyncSession = Depends(get_db)):
    try:
        report = await diagnosis_service.diagnose_issue(db, issue_id, use_llm=payload.use_llm if payload else True); await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback(); raise _to_http_error(exc)
    except diagnosis_service.DiagnosisError as exc:
        await db.rollback(); raise HTTPException(status_code=400, detail=str(exc))
    return report
@router.post("/{issue_id}/regression-case", response_model=RegressionCaseRead, status_code=201)
async def create_regression_case(issue_id: int, payload: RegressionCaseRequest | None = None, db: AsyncSession = Depends(get_db)):
    try:
        case, version = await diagnosis_service.create_regression_case_from_issue(db, issue_id, case_code=payload.case_code if payload else None, tags=payload.tags if payload else None)
        tags = [item.tag for item in await case_service.list_tags(db, case.id)]; await db.commit()
    except IssueNotFoundError as exc:
        await db.rollback(); raise _to_http_error(exc)
    except diagnosis_service.IssueNotDiagnosableError as exc:
        await db.rollback(); raise HTTPException(status_code=409, detail=str(exc))
    except diagnosis_service.DiagnosisError as exc:
        await db.rollback(); raise HTTPException(status_code=400, detail=str(exc))
    except IntegrityError:
        await db.rollback(); raise HTTPException(status_code=409, detail="case_code already exists")
    return {"issue_id": issue_id, "case_id": case.id, "case_code": case.case_code, "case_name": case.case_name, "category": case.category, "case_version_id": version.id, "version": version.version, "tags": tags}
```
`app/cli.py`：`build_parser()` 的 `return parser` 之前加：
```python
    diagnose = sub.add_parser("diagnose", help="自动分析问题根因")
    diagnose.add_argument("--issue-id", type=int, required=True); diagnose.add_argument("--no-llm", action="store_true", help="只跑规则归因"); diagnose.add_argument("--json", action="store_true")
    case_from_issue = sub.add_parser("case-from-issue", help="从问题生成回归用例")
    case_from_issue.add_argument("--issue-id", type=int, required=True); case_from_issue.add_argument("--case-code"); case_from_issue.add_argument("--json", action="store_true")
```
`async_main` 之前加：
```python
async def run_diagnose(args) -> int:
    from app.services import diagnosis_service
    async with AsyncSessionLocal() as session:
        try: report = await diagnosis_service.diagnose_issue(session, args.issue_id, use_llm=not args.no_llm); await session.commit()
        except (issue_service.IssueServiceError, diagnosis_service.DiagnosisError) as exc:
            print(f"[diagnose] {exc}", file=sys.stderr); return EXIT_ERROR
    if args.json: print(json.dumps(report, ensure_ascii=False, default=str))
    else:
        print(f"[diagnose] issue={report['issue_id']} method={report['analysis_method']} confirmed={report['confirmed_cause'] or '-'}")
        for item in report["candidates"]: print(f"  {item['cause']}: {item['confidence']} ({item['source']})")
    return EXIT_PASSED
async def run_case_from_issue(args) -> int:
    from app.services import case_service, diagnosis_service
    async with AsyncSessionLocal() as session:
        try: case, version = await diagnosis_service.create_regression_case_from_issue(session, args.issue_id, case_code=args.case_code); tags = [item.tag for item in await case_service.list_tags(session, case.id)]; await session.commit()
        except (issue_service.IssueServiceError, diagnosis_service.DiagnosisError) as exc:
            print(f"[case-from-issue] {exc}", file=sys.stderr); return EXIT_ERROR
        payload = {"issue_id": args.issue_id, "case_id": case.id, "case_code": case.case_code, "case_name": case.case_name, "case_version_id": version.id, "version": version.version, "tags": tags}
    if args.json: print(json.dumps(payload, ensure_ascii=False))
    else: print(f"[case-from-issue] case={payload['case_code']} version={payload['version']} tags={','.join(tags)}")
    return EXIT_PASSED
```
`async_main` 分发中，`if args.command == "online-report"` 之后加：
```python
        if args.command == "diagnose": return await run_diagnose(args)
        if args.command == "case-from-issue": return await run_case_from_issue(args)
```
- [ ] **Step 4: 运行测试**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_diagnosis_api.py -q` → Expected: 2 passed。
Run: `.\.venv\Scripts\python.exe -m pytest -q` → Expected: 全量测试无新增失败。
- [ ] **Step 5: 提交**
```powershell
git add app/schemas/diagnosis.py app/api/issues.py app/cli.py tests/test_diagnosis_api.py
git commit -m "feat: expose issue diagnosis and regression case generation apis and cli"
```
## 跨计划依赖
- 「Transcript Ledger」计划：可选读取 `transcript_service.list_events` 定位 `RETRIEVAL`/`ERROR` 事件；未执行时按 ImportError/读取异常降级为空事件，测试不依赖该计划。
- 现有「问题管理」「用例管理」服务：复用 `issue_service.add_analysis/link_case/list_evidence` 与 `case_service.create_case/create_version/add_tag/list_tags`，不改其签名；后续「变更回归与门禁」计划可直接消费本计划生成的 `REGRESSION_CASE` 关联用例，按 `regression` 标签筛选回归集。
