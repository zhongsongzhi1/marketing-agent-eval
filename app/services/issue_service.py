"""问题管理服务：从 FAIL 结果沉淀问题、收集证据、记录根因分析。"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    EvalCase,
    EvalCaseRun,
    EvalIssue,
    EvalIssueAnalysis,
    EvalIssueCase,
    EvalIssueEvidence,
    EvalResult,
)
from app.services.query_utils import like_pattern
from app.services.result_scope import exclude_replay_results

STATUS_PENDING = "PENDING"
STATUS_ANALYZING = "ANALYZING"
STATUS_ROOT_CAUSE_CONFIRMED = "ROOT_CAUSE_CONFIRMED"
STATUS_FIXED = "FIXED"
STATUS_CLOSED = "CLOSED"

METRIC_BUSINESS_TYPE = {
    "product_accuracy": "PRODUCT_INFORMATION_ERROR",
    "marketing_compliance": "MARKETING_COMPLIANCE",
    "sms_length": "CONTENT_QUALITY",
}


class IssueServiceError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class IssueNotFoundError(IssueServiceError):
    pass


class IssueAlreadyExistsError(IssueServiceError):
    pass


class ResultNotFailedError(IssueServiceError):
    pass


def _new_issue_code() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"ISSUE-{stamp}-{uuid.uuid4().hex[:6].upper()}"


async def get_issue(session: AsyncSession, issue_id: int) -> EvalIssue:
    issue = await session.get(EvalIssue, issue_id)
    if issue is None:
        raise IssueNotFoundError(f"issue {issue_id} not found")
    return issue


ISSUE_SORTS = {
    "id_desc": (EvalIssue.id.desc(),),
    "id_asc": (EvalIssue.id.asc(),),
    "created_at_desc": (EvalIssue.created_at.desc(), EvalIssue.id.desc()),
    "created_at_asc": (EvalIssue.created_at.asc(), EvalIssue.id.asc()),
}


def _issue_conditions(
    *,
    status: str | None,
    severity: str | None,
    business_issue_type: str | None,
    keyword: str | None,
) -> list:
    conditions = []
    if status is not None:
        conditions.append(EvalIssue.status == status)
    if severity is not None:
        conditions.append(EvalIssue.severity == severity)
    if business_issue_type is not None:
        conditions.append(EvalIssue.business_issue_type == business_issue_type)
    if keyword and keyword.strip():
        pattern = like_pattern(keyword)
        conditions.append(
            or_(
                EvalIssue.issue_code.ilike(pattern, escape="\\"),
                EvalIssue.title.ilike(pattern, escape="\\"),
            )
        )
    return conditions


async def list_issues(
    session: AsyncSession,
    *,
    status: str | None = None,
    severity: str | None = None,
    business_issue_type: str | None = None,
    keyword: str | None = None,
    sort: str = "id_desc",
    limit: int = 20,
    offset: int = 0,
) -> list[EvalIssue]:
    statement = select(EvalIssue).where(
        *_issue_conditions(
            status=status,
            severity=severity,
            business_issue_type=business_issue_type,
            keyword=keyword,
        )
    )
    order = ISSUE_SORTS.get(sort, ISSUE_SORTS["id_desc"])
    result = await session.execute(
        statement.order_by(*order).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def count_issues(
    session: AsyncSession,
    *,
    status: str | None = None,
    severity: str | None = None,
    business_issue_type: str | None = None,
    keyword: str | None = None,
) -> int:
    statement = select(func.count()).select_from(EvalIssue).where(
        *_issue_conditions(
            status=status,
            severity=severity,
            business_issue_type=business_issue_type,
            keyword=keyword,
        )
    )
    return int(await session.scalar(statement) or 0)


async def create_issue(
    session: AsyncSession,
    *,
    title: str,
    business_issue_type: str,
    severity: str,
    description: str | None = None,
    issue_code: str | None = None,
    source_type: str | None = None,
    source_run_id: int | None = None,
    source_case_run_id: int | None = None,
    source_eval_result_id: int | None = None,
    assignee: str | None = None,
) -> EvalIssue:
    if not any((source_run_id, source_case_run_id, source_eval_result_id)):
        raise IssueServiceError("issue must reference at least one source")

    issue = EvalIssue(
        issue_code=issue_code or _new_issue_code(),
        title=title,
        business_issue_type=business_issue_type,
        severity=severity,
        description=description,
        source_type=source_type,
        source_run_id=source_run_id,
        source_case_run_id=source_case_run_id,
        source_eval_result_id=source_eval_result_id,
        assignee=assignee,
    )
    session.add(issue)
    await session.flush()
    return issue


async def create_issue_from_result(
    session: AsyncSession,
    eval_result_id: int,
    *,
    source_type: str = "OFFLINE_EVALUATION",
) -> tuple[EvalIssue, EvalIssueEvidence]:
    """把一条 FAIL 评测结果沉淀成问题，并自动写入一条评测证据。"""

    result = await session.get(EvalResult, eval_result_id)
    if result is None:
        raise IssueNotFoundError(f"eval result {eval_result_id} not found")
    if result.status != "FAIL":
        raise ResultNotFailedError(
            f"eval result {eval_result_id} is {result.status}, only FAIL can be promoted"
        )

    existing = await session.scalar(
        select(EvalIssue.id).where(EvalIssue.source_eval_result_id == eval_result_id)
    )
    if existing is not None:
        raise IssueAlreadyExistsError(
            f"issue {existing} already exists for eval result {eval_result_id}"
        )

    details = result.details or {}
    business_type = METRIC_BUSINESS_TYPE.get(
        result.metric_name, "CONTENT_QUALITY"
    )
    severity = "HIGH" if details.get("risk_level") == "HIGH" else "MEDIUM"

    issue = await create_issue(
        session,
        title=f"{result.metric_name} 评测未通过（{result.evaluator_name}）",
        business_issue_type=business_type,
        severity=severity,
        description=details.get("reason"),
        source_type=source_type,
        source_run_id=result.agent_run_id,
        source_case_run_id=result.case_run_id,
        source_eval_result_id=result.id,
    )

    evidence = await add_evidence(
        session,
        issue.id,
        evidence_type="EVALUATION_RESULT",
        evidence_source=result.evaluator_name,
        expected_value={"expected": details.get("checked")},
        actual_value={
            "missing": details.get("missing"),
            "matched_content": details.get("matched_content"),
        },
        evidence_content=details,
    )
    return issue, evidence


async def promote_failed_results(
    session: AsyncSession, task_id: int
) -> tuple[list[EvalIssue], int]:
    """把某任务下尚未沉淀的 FAIL 结果批量转成问题。

    返回 (新建的问题列表, 因已存在问题而跳过的数量)，便于门禁失败后一键闭环。
    """

    rows = (
        await session.execute(
            select(EvalResult.id)
            .join(EvalCaseRun, EvalCaseRun.id == EvalResult.case_run_id)
            .outerjoin(EvalIssue, EvalIssue.source_eval_result_id == EvalResult.id)
            .where(
                EvalCaseRun.task_id == task_id,
                EvalResult.status == "FAIL",
                EvalIssue.id.is_(None),
                exclude_replay_results(),
            )
            .order_by(EvalResult.id)
        )
    ).scalars().all()

    skipped = await session.scalar(
        select(func.count())
        .select_from(EvalIssue)
        .join(EvalResult, EvalResult.id == EvalIssue.source_eval_result_id)
        .join(EvalCaseRun, EvalCaseRun.id == EvalResult.case_run_id)
        .where(
            EvalCaseRun.task_id == task_id,
            EvalResult.status == "FAIL",
            exclude_replay_results(),
        )
    )

    issues: list[EvalIssue] = []
    for result_id in rows:
        issue, _ = await create_issue_from_result(session, result_id)
        issues.append(issue)
    return issues, int(skipped or 0)


async def update_issue(
    session: AsyncSession,
    issue_id: int,
    *,
    title: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    description: str | None = None,
    assignee: str | None = None,
    confirmed_root_cause: str | None = None,
) -> EvalIssue:
    issue = await get_issue(session, issue_id)
    if title is not None:
        issue.title = title
    if severity is not None:
        issue.severity = severity
    if description is not None:
        issue.description = description
    if assignee is not None:
        issue.assignee = assignee
    if confirmed_root_cause is not None:
        issue.confirmed_root_cause = confirmed_root_cause

    if status is not None:
        issue.status = status
        if status == STATUS_FIXED and issue.resolved_at is None:
            issue.resolved_at = datetime.now(timezone.utc)
        if status == STATUS_CLOSED:
            issue.closed_at = datetime.now(timezone.utc)

    await session.flush()
    return issue


# ---------------------------------------------------------------- 证据


async def add_evidence(
    session: AsyncSession,
    issue_id: int,
    *,
    evidence_type: str,
    evidence_source: str | None = None,
    trace_id: str | None = None,
    event_id: int | None = None,
    expected_value: dict | None = None,
    actual_value: dict | None = None,
    evidence_content: dict | None = None,
) -> EvalIssueEvidence:
    await get_issue(session, issue_id)
    evidence = EvalIssueEvidence(
        issue_id=issue_id,
        evidence_type=evidence_type,
        evidence_source=evidence_source,
        trace_id=trace_id,
        event_id=event_id,
        expected_value=expected_value,
        actual_value=actual_value,
        evidence_content=evidence_content,
    )
    session.add(evidence)
    await session.flush()
    return evidence


async def list_evidence(
    session: AsyncSession, issue_id: int
) -> list[EvalIssueEvidence]:
    await get_issue(session, issue_id)
    result = await session.execute(
        select(EvalIssueEvidence)
        .where(EvalIssueEvidence.issue_id == issue_id)
        .order_by(EvalIssueEvidence.id)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------- 根因分析


async def add_analysis(
    session: AsyncSession,
    issue_id: int,
    *,
    analysis_summary: str,
    candidate_causes: list[dict] | None = None,
    analysis_method: str = "MANUAL",
    confidence: float | None = None,
    confirmed_cause: str | None = None,
    reviewer: str | None = None,
) -> EvalIssueAnalysis:
    issue = await get_issue(session, issue_id)
    analysis = EvalIssueAnalysis(
        issue_id=issue_id,
        analysis_method=analysis_method,
        candidate_causes={"candidates": candidate_causes or []},
        confidence=confidence,
        confirmed_cause=confirmed_cause,
        analysis_summary=analysis_summary,
        reviewer=reviewer,
        reviewed_at=datetime.now(timezone.utc) if confirmed_cause else None,
    )
    session.add(analysis)

    if confirmed_cause:
        issue.confirmed_root_cause = confirmed_cause
        if issue.status in (STATUS_PENDING, STATUS_ANALYZING):
            issue.status = STATUS_ROOT_CAUSE_CONFIRMED
    elif issue.status == STATUS_PENDING:
        issue.status = STATUS_ANALYZING

    await session.flush()
    return analysis


async def list_analyses(
    session: AsyncSession, issue_id: int
) -> list[EvalIssueAnalysis]:
    await get_issue(session, issue_id)
    result = await session.execute(
        select(EvalIssueAnalysis)
        .where(EvalIssueAnalysis.issue_id == issue_id)
        .order_by(EvalIssueAnalysis.id)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------- 用例关联


async def link_case(
    session: AsyncSession,
    issue_id: int,
    *,
    case_id: int,
    relation_type: str,
    case_version_id: int | None = None,
) -> EvalIssueCase:
    await get_issue(session, issue_id)
    case = await session.get(EvalCase, case_id)
    if case is None:
        raise IssueNotFoundError(f"case {case_id} not found")

    link = EvalIssueCase(
        issue_id=issue_id,
        case_id=case_id,
        case_version_id=case_version_id,
        relation_type=relation_type,
    )
    session.add(link)
    await session.flush()
    return link


async def list_issue_cases(
    session: AsyncSession, issue_id: int
) -> list[EvalIssueCase]:
    await get_issue(session, issue_id)
    result = await session.execute(
        select(EvalIssueCase)
        .where(EvalIssueCase.issue_id == issue_id)
        .order_by(EvalIssueCase.id)
    )
    return list(result.scalars().all())
