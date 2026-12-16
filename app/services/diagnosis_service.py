"""问题自动根因分析与回归用例自动生成：规则先跑，LLM 只做候选内复核，事件账本缺失时降级。"""

import json

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.evaluation import llm_judge
from app.evaluation.evaluators import DEFAULT_RUBRICS
from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseRun,
    EvalCaseVersion,
    EvalIssue,
    EvalIssueCase,
    EvalProductSnapshot,
    EvalResult,
)
from app.services import case_service, issue_service
from app.services.result_scope import RUN_MODE_REPLAY, exclude_replay_results

HIGH_SEVERITIES, LLM_METRIC = ("HIGH", "CRITICAL"), "issue_root_cause"

CATEGORY_BY_BUSINESS_TYPE = {
    "MARKETING_COMPLIANCE": "MARKETING_COMPLIANCE",
    "PRODUCT_INFORMATION_ERROR": "PRODUCT_ACCURACY",
    "AGENT_EXECUTION_ERROR": "AGENT_EXECUTION",
    "CONTENT_QUALITY": "CONTENT_QUALITY",
    "PERSONA_MISMATCH": "CONTENT_QUALITY",
    "SELLING_POINT_MISSING": "CONTENT_QUALITY",
    "CHANNEL_MISMATCH": "CONTENT_QUALITY",
}


class DiagnosisError(ValueError):
    """归因/回归用例生成的业务规则错误，API 层据此映射为 4xx。"""


class IssueNotDiagnosableError(DiagnosisError):
    pass


def _detail_slices(details: dict | None) -> list[dict]:
    if not isinstance(details, dict):
        return []
    return [details, *[details[key] for key in ("rule", "llm") if isinstance(details.get(key), dict)]]


def _add(candidates: list[dict], cause: str, confidence: float, reason: str) -> None:
    confidence = round(max(0.0, min(confidence, 1.0)), 4)
    for item in candidates:
        if item["cause"] == cause:
            if confidence > item["confidence"]:
                item.update(confidence=confidence, reason=reason)
            return
    candidates.append(
        {"cause": cause, "confidence": confidence, "reason": reason, "source": "RULE"}
    )


def _rule_candidates(issue, results, run, snapshot, events) -> list[dict]:
    candidates: list[dict] = []
    failed = [item for item in results if item.status in ("FAIL", "ERROR")]
    metrics = {item.metric_name for item in failed}
    slices = [detail for item in failed for detail in _detail_slices(item.details)]
    matched = [word for detail in slices for word in (detail.get("matched_content") or [])]
    missing: dict = {}
    for detail in slices:
        for field, payload in (detail.get("missing") or {}).items():
            missing[field] = payload.get("expected") if isinstance(payload, dict) else payload
    over_length = any(
        isinstance(d.get("length"), int)
        and isinstance(d.get("max_chars"), int)
        and d["length"] > d["max_chars"]
        for d in slices
    )

    if any(item.status == "ERROR" for item in results):
        _add(candidates, "EVALUATOR_ERROR", 0.9, "评测器执行返回 ERROR，先排除评测器自身问题")
    if run is not None and (run.status != "SUCCESS" or run.error_message):
        _add(
            candidates,
            "AGENT_EXECUTION_ERROR",
            0.95,
            f"Agent 运行状态 {run.status}：{run.error_message or '无错误信息'}",
        )
    elif run is not None and not (run.output_data or {}):
        _add(candidates, "AGENT_EXECUTION_ERROR", 0.85, "Agent 运行成功但没有输出内容")
    if matched or "marketing_compliance" in metrics:
        _add(candidates, "PROMPT_ERROR", 0.8, f"文案命中违规词 {matched}，提示词缺少合规约束")
        _add(candidates, "COMPLIANCE_RULE_ERROR", 0.55, "合规词表或规则可能未覆盖该表达")
    if missing or "product_accuracy" in metrics:
        snapshot_data = (snapshot.product_data if snapshot is not None else {}) or {}
        data_confidence = (
            0.85
            if missing and not any(str(v) in str(snapshot_data) for v in missing.values())
            else 0.65
        )
        retrieval = [item for item in events if getattr(item, "event_type", None) == "RETRIEVAL"]
        retrieval_text = " ".join(str(getattr(item, "payload", "")) for item in retrieval)
        retrieval_confidence = (
            0.8
            if retrieval and missing and not all(str(v) in retrieval_text for v in missing.values())
            else 0.5
        )
        _add(candidates, "DATA_ERROR", data_confidence, f"产品事实缺失或不一致：{sorted(missing)}")
        _add(candidates, "RETRIEVAL_ERROR", retrieval_confidence, "检索上下文未提供或未命中预期产品事实")
    if over_length or "sms_length" in metrics:
        _add(candidates, "PROMPT_ERROR", 0.7, "文案长度超出渠道限制，提示词未约束长度")
        _add(candidates, "CHANNEL_MISMATCH", 0.6, "渠道长度约束与生成策略不匹配")
    if not candidates:
        if any(item.evaluator_type == "LLM" for item in failed):
            _add(candidates, "MODEL_GENERATION_ERROR", 0.5, "LLM 评测未通过且没有更强的规则证据")
        else:
            _add(candidates, "TEST_CASE_ERROR", 0.4, "未识别出明确技术根因，需复核用例预期")
    return sorted(candidates, key=lambda item: item["confidence"], reverse=True)


def _high_risk(issue: EvalIssue, candidates: list[dict]) -> bool:
    # 评测器自身可能误判，出现 EVALUATOR_ERROR 时不允许自动确认根因
    return issue.severity in HIGH_SEVERITIES or any(
        item["cause"] == "EVALUATOR_ERROR" for item in candidates
    )


async def _related_results(session: AsyncSession, issue: EvalIssue) -> list[EvalResult]:
    conditions = []
    if issue.source_run_id:
        conditions.append(EvalResult.agent_run_id == issue.source_run_id)
    if issue.source_case_run_id:
        conditions.append(EvalResult.case_run_id == issue.source_case_run_id)
    if issue.source_eval_result_id:
        conditions.append(EvalResult.id == issue.source_eval_result_id)
    if not conditions:
        return []
    return list(
        (
            await session.execute(
                select(EvalResult)
                .where(or_(*conditions), exclude_replay_results())
                .order_by(EvalResult.id)
            )
        ).scalars().all()
    )


async def _source_run(
    session: AsyncSession, issue: EvalIssue, results: list[EvalResult]
) -> AgentRun | None:
    if issue.source_run_id:
        run = await session.get(AgentRun, issue.source_run_id)
        # 回放运行只是重放源运行的产物，不能作为归因证据
        if run is not None and run.run_mode != RUN_MODE_REPLAY:
            return run
    for item in results:
        if item.agent_run_id:
            run = await session.get(AgentRun, item.agent_run_id)
            if run is not None and run.run_mode != RUN_MODE_REPLAY:
                return run
    if issue.source_case_run_id:
        return await session.scalar(
            select(AgentRun)
            .where(
                AgentRun.case_run_id == issue.source_case_run_id,
                AgentRun.run_mode != RUN_MODE_REPLAY,
            )
            .order_by(AgentRun.id.desc())
            .limit(1)
        )
    return None


async def _load_snapshot(
    session: AsyncSession, run: AgentRun | None
) -> EvalProductSnapshot | None:
    if run is None or run.product_snapshot_id is None:
        return None
    return await session.get(EvalProductSnapshot, run.product_snapshot_id)


async def _load_events(session: AsyncSession, agent_run_id: int | None) -> list:
    if agent_run_id is None:
        return []
    try:
        from app.services import transcript_service
    except ImportError:
        return []
    try:
        async with session.begin_nested():  # SAVEPOINT：读失败只回滚保存点，不污染外层事务
            return await transcript_service.list_events(session, agent_run_id)
    except Exception:  # noqa: BLE001 事件表未迁移或读取失败时降级为无事件归因
        return []


async def _llm_refine(
    issue: EvalIssue, candidates: list[dict], evidence: dict
) -> list[dict] | None:
    if not settings.LLM_API_KEY:
        return None
    options = ", ".join(item["cause"] for item in candidates)
    rubric = (
        "你在做营销文案 Agent 质量问题的根因归因。"
        f"业务问题类型：{issue.business_issue_type}；现象：{issue.title}。"
        f"只能从这些候选根因中选择：{options}。"
        '只输出 JSON：{"pass": true/false, "score": 0~1, "cause": "...", '
        '"confidence": 0~1, "reason": "..."}。'
        "pass 表示该归因是否成立，score 与 confidence 为同一 0~1 置信度（数值一致）。"
        f"证据：{json.dumps(evidence, ensure_ascii=False, default=str)}"
    )
    try:
        verdict = await llm_judge.get_llm_judge().judge(
            metric=LLM_METRIC,
            rubric=rubric,
            copy_text=json.dumps(
                evidence.get("agent_run") or {}, ensure_ascii=False, default=str
            ),
            expected={"candidates": [item["cause"] for item in candidates]},
            product_data=evidence.get("product_snapshot") or {},
        )
    except Exception:  # noqa: BLE001 LLM 任何失败（含响应结构异常）都降级为纯规则归因
        return None
    raw, allowed = verdict.raw or {}, [item["cause"] for item in candidates]
    cause, raw_confidence = (
        raw.get("cause") if raw.get("cause") in allowed else candidates[0]["cause"],
        raw.get("confidence", verdict.score),
    )
    try:
        confidence = round(
            max(
                0.0,
                min(
                    float(raw_confidence)
                    if raw_confidence is not None
                    else candidates[0]["confidence"],
                    1.0,
                ),
            ),
            4,
        )
    except (TypeError, ValueError):
        confidence = candidates[0]["confidence"]
    reason = str(raw.get("reason") or verdict.reason or candidates[0]["reason"])
    merged = [
        {**item, "confidence": max(item["confidence"], confidence), "reason": reason, "source": "HYBRID"}
        if item["cause"] == cause
        else item
        for item in candidates
    ]
    return sorted(merged, key=lambda item: item["confidence"], reverse=True)


async def diagnose_issue(
    session: AsyncSession, issue_id: int, *, use_llm: bool = True
) -> dict:
    issue = await issue_service.get_issue(session, issue_id)
    results = await _related_results(session, issue)
    run = await _source_run(session, issue, results)
    snapshot, events = (
        await _load_snapshot(session, run),
        await _load_events(session, run.id if run is not None else None),
    )
    candidates = _rule_candidates(issue, results, run, snapshot, events)
    evidence = {
        "business_issue_type": issue.business_issue_type,
        "severity": issue.severity,
        "issue_title": issue.title,
        "results": [
            {"metric": item.metric_name, "status": item.status, "details": item.details}
            for item in results
        ],
        "agent_run": None
        if run is None
        else {
            "status": run.status,
            "error_message": run.error_message,
            "input_data": run.input_data,
            "output_data": run.output_data,
            "trace_id": run.trace_id,
        },
        "product_snapshot": None if snapshot is None else snapshot.product_data,
        "events": [
            {
                "event_type": getattr(item, "event_type", None),
                "payload": getattr(item, "payload", None),
            }
            for item in events
        ],
    }
    method = "RULE"
    if use_llm:
        refined = await _llm_refine(issue, candidates, evidence)
        if refined is not None:
            candidates, method = refined, "HYBRID"
    top = candidates[0]
    required_manual_review = _high_risk(issue, candidates)
    confirmed = (
        top["cause"]
        if not required_manual_review and len(candidates) == 1 and top["confidence"] >= 0.8
        else None
    )
    summary = f"{method} 归因，首选 {top['cause']}，候选 {len(candidates)} 个" + (
        "；高风险，需人工确认" if required_manual_review else ""
    )
    analysis = await issue_service.add_analysis(
        session,
        issue_id,
        analysis_summary=summary,
        candidate_causes=candidates,
        analysis_method=method,
        confidence=top["confidence"],
        confirmed_cause=confirmed,
    )
    evidence_count = (
        len(await issue_service.list_evidence(session, issue_id))
        + len(results)
        + sum(1 for item in (run, snapshot) if item is not None)
        + len(events)
    )
    return {
        "issue_id": issue_id,
        "analysis_id": analysis.id,
        "analysis_method": method,
        "candidates": candidates,
        "confirmed_cause": confirmed,
        "required_manual_review": required_manual_review,
        "evidence_count": evidence_count,
    }


# ---------------------------------------------------------------- 回归用例生成


async def _case_version_for_run(
    session: AsyncSession, run: AgentRun | None
) -> EvalCaseVersion | None:
    if run is None or run.case_run_id is None:
        return None
    case_run = await session.get(EvalCaseRun, run.case_run_id)
    if case_run is None or case_run.case_version_id is None:
        return None
    return await session.get(EvalCaseVersion, case_run.case_version_id)


def _expected_facts_from_details(failed: list[EvalResult], snapshot_data: dict) -> dict:
    facts: dict = {}
    for result in failed:
        for detail in _detail_slices(result.details):
            facts.update(
                {
                    field: payload.get("expected")
                    if isinstance(payload, dict)
                    else payload
                    for field, payload in (detail.get("missing") or {}).items()
                }
            )
            facts.update(
                {
                    field: snapshot_data[field]
                    for field in detail.get("checked") or []
                    if field not in facts and field in snapshot_data
                }
            )
    return facts


async def _build_expected_facts(
    session: AsyncSession,
    run: AgentRun,
    failed: list[EvalResult],
    snapshot: EvalProductSnapshot | None,
) -> dict:
    snapshot_data = (snapshot.product_data if snapshot is not None else {}) or {}
    facts = _expected_facts_from_details(failed, snapshot_data)
    if facts:
        return facts
    case_version = await _case_version_for_run(session, run)
    if case_version is not None and case_version.expected_facts:
        return dict(case_version.expected_facts)
    return {
        key: value
        for key, value in snapshot_data.items()
        if isinstance(value, (str, int, float))
    }


def _spec_for_result(result: EvalResult, expected_facts: dict) -> dict:
    metric = result.metric_name
    details = _detail_slices(result.details)
    rubric = next((detail.get("rubric") for detail in details if detail.get("rubric")), None)
    max_chars = next(
        (detail.get("max_chars") for detail in details if detail.get("max_chars")), None
    )
    if metric == "marketing_compliance":
        return {metric: {"enabled": True, "evaluator": "rule", "checks": ["forbidden_words"]}}
    if metric == "product_accuracy":
        return {
            metric: {
                "enabled": True,
                "evaluator": "rule",
                "checks": list(expected_facts) or ["interest_rate"],
            }
        }
    if metric == "sms_length":
        return {
            metric: {
                "enabled": True,
                "evaluator": "rule",
                "config": {"max_chars": int(max_chars or 70)},
            }
        }
    return {
        metric: {
            "enabled": True,
            "evaluator": "rule_and_llm",
            "rubric": rubric
            or DEFAULT_RUBRICS.get(metric)
            or f"判断输出是否满足指标：{metric}",
        }
    }


async def _build_specs(
    session: AsyncSession,
    run: AgentRun,
    failed: list[EvalResult],
    expected_facts: dict,
) -> dict:
    specs: dict = {}
    for result in failed:
        specs.update(_spec_for_result(result, expected_facts))
    if specs:
        return specs
    case_version = await _case_version_for_run(session, run)
    if case_version is not None and case_version.evaluation_specs:
        return dict(case_version.evaluation_specs)
    return {
        "marketing_compliance": {
            "enabled": True,
            "evaluator": "rule",
            "checks": ["forbidden_words"],
        }
    }


async def _existing_regression_case(
    session: AsyncSession, issue_id: int
) -> tuple[EvalCase, EvalCaseVersion] | None:
    link = await session.scalar(
        select(EvalIssueCase)
        .where(
            EvalIssueCase.issue_id == issue_id,
            EvalIssueCase.relation_type == "REGRESSION_CASE",
        )
        .order_by(EvalIssueCase.id)
        .limit(1)
    )
    if link is None:
        return None
    case = await case_service.get_case(session, link.case_id)
    version = None
    if link.case_version_id:
        candidate = await session.get(EvalCaseVersion, link.case_version_id)
        if candidate is not None and candidate.case_id == case.id:
            version = candidate
    version = version or await session.scalar(
        select(EvalCaseVersion)
        .where(EvalCaseVersion.case_id == case.id)
        .order_by(EvalCaseVersion.version.desc())
        .limit(1)
    )
    if version is None:
        raise IssueNotDiagnosableError(f"regression case {case.id} has no version")
    return case, version


async def create_regression_case_from_issue(
    session: AsyncSession,
    issue_id: int,
    *,
    case_code: str | None = None,
    tags: list[str] | None = None,
) -> tuple[EvalCase, EvalCaseVersion]:
    issue = await issue_service.get_issue(session, issue_id)
    existing = await _existing_regression_case(session, issue_id)
    if existing is not None:
        return existing
    results = await _related_results(session, issue)
    run = await _source_run(session, issue, results)
    if run is None:
        raise IssueNotDiagnosableError(
            f"issue {issue_id} has no source agent run to build regression case"
        )
    failed = [item for item in results if item.status in ("FAIL", "ERROR")]
    snapshot = await _load_snapshot(session, run)
    expected_facts = await _build_expected_facts(session, run, failed, snapshot)
    specs = await _build_specs(session, run, failed, expected_facts)
    try:
        async with session.begin_nested():
            case = await case_service.create_case(
                session,
                case_code=case_code or f"REGCASE-{issue.issue_code}",
                case_name=f"回归：{issue.title}"[:128],
                category=CATEGORY_BY_BUSINESS_TYPE.get(
                    issue.business_issue_type, "CONTENT_QUALITY"
                ),
            )
            version = await case_service.create_version(
                session,
                case.id,
                version=1,
                input_data=dict(run.input_data or {}),
                expected_facts=expected_facts or None,
                evaluation_specs=specs,
                product_snapshot_id=run.product_snapshot_id,
                source="GENERATED",
                approval_status="APPROVED",
                created_by="diagnosis_service",
            )
            for tag in dict.fromkeys(["regression", issue.issue_code, *(tags or [])]):
                if tag:
                    await case_service.add_tag(session, case.id, tag)
            await issue_service.link_case(
                session,
                issue_id,
                case_id=case.id,
                relation_type="REGRESSION_CASE",
                case_version_id=version.id,
            )
            await session.flush()
    except IntegrityError:
        # 并发下另一个请求已抢先创建，复用其结果而不是报错
        existing = await _existing_regression_case(session, issue_id)
        if existing is None:
            raise DiagnosisError(
                f"failed to create regression case for issue {issue_id}"
            )
        return existing
    return case, version
