"""只读浏览页面：服务端渲染任务、用例、问题的列表与详情，不提供任何写操作。"""

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models import (
    AgentRun,
    EvalCase,
    EvalCaseVersion,
    EvalDataset,
    EvalIssue,
    EvalResult,
    EvalTask,
)
from app.reporting import ui_html
from app.services import case_service, issue_service, task_service
from app.services.result_scope import exclude_replay_results

router = APIRouter(prefix="/ui", tags=["UI"])

CASE_RUN_DETAIL_LIMIT = 100


async def _count(session: AsyncSession, model) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


def _not_found(message: str, back_href: str, back_text: str) -> HTMLResponse:
    """业务对象不存在时返回 404 页面，而不是抛未处理异常。"""

    return HTMLResponse(
        content=ui_html.render_not_found(message, back_href=back_href, back_text=back_text),
        status_code=404,
    )


@router.get("", response_class=HTMLResponse)
async def overview_page(db: AsyncSession = Depends(get_db)):
    """总览页：任务、用例、问题、数据集的数量与列表入口。"""

    counts = {
        "tasks": await _count(db, EvalTask),
        "cases": await _count(db, EvalCase),
        "issues": await _count(db, EvalIssue),
        "datasets": await _count(db, EvalDataset),
    }
    return HTMLResponse(content=ui_html.render_overview(counts))


@router.get("/tasks", response_class=HTMLResponse)
async def task_list_page(
    q: str | None = Query(default=None),
    status: str | None = Query(default=None),
    evaluation_mode: str | None = Query(default=None),
    sort: str = Query(default="id_desc"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """任务列表：支持关键字搜索、过滤、排序与总数统计。"""

    filters = {
        "status": status,
        "evaluation_mode": evaluation_mode,
        "keyword": q,
    }
    tasks = await task_service.list_tasks(
        db, **filters, sort=sort, limit=limit, offset=offset
    )
    total = await task_service.count_tasks(db, **filters)
    return HTMLResponse(
        content=ui_html.render_task_list(
            tasks,
            keyword=q,
            status=status,
            evaluation_mode=evaluation_mode,
            sort=sort,
            total=total,
            limit=limit,
            offset=offset,
        )
    )


async def _load_task_execution_details(
    db: AsyncSession, task_id: int
) -> tuple[list, dict, dict, dict]:
    """取任务下的 Case Run、用例信息、非回放 AgentRun 与评测结果明细。"""

    case_runs = await task_service.list_case_runs(
        db, task_id, limit=CASE_RUN_DETAIL_LIMIT
    )
    if not case_runs:
        return case_runs, {}, {}, {}

    case_run_ids = [item.id for item in case_runs]
    version_ids = {item.case_version_id for item in case_runs}
    rows = (
        await db.execute(
            select(
                EvalCaseVersion.id,
                EvalCaseVersion.version,
                EvalCase.id,
                EvalCase.case_code,
                EvalCase.case_name,
            )
            .join(EvalCase, EvalCase.id == EvalCaseVersion.case_id)
            .where(EvalCaseVersion.id.in_(version_ids))
        )
    ).all()
    case_info = {
        row[0]: {
            "version": row[1],
            "case_id": row[2],
            "case_code": row[3],
            "case_name": row[4],
        }
        for row in rows
    }

    runs = (
        await db.execute(
            select(AgentRun)
            .where(
                AgentRun.case_run_id.in_(case_run_ids),
                AgentRun.run_mode != "REPLAY",
            )
            .order_by(AgentRun.id)
        )
    ).scalars()
    agent_runs = {run.case_run_id: run for run in runs}

    results = (
        await db.execute(
            select(EvalResult)
            .where(
                EvalResult.case_run_id.in_(case_run_ids),
                exclude_replay_results(),
            )
            .order_by(EvalResult.case_run_id, EvalResult.metric_name)
        )
    ).scalars()
    results_by_run: dict[int, list] = {}
    for result in results:
        results_by_run.setdefault(result.case_run_id, []).append(result)
    return case_runs, case_info, agent_runs, results_by_run


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
async def task_detail_page(task_id: int, db: AsyncSession = Depends(get_db)):
    """任务详情：元数据、聚合计数、配置快照、执行明细与报告入口。"""

    try:
        task = await task_service.get_task(db, task_id)
    except task_service.TaskNotFoundError as exc:
        return _not_found(str(exc), "/ui/tasks", "返回任务列表")
    case_runs, case_info, agent_runs, results_by_run = (
        await _load_task_execution_details(db, task_id)
    )
    return HTMLResponse(
        content=ui_html.render_task_detail(
            task,
            case_runs=case_runs,
            case_info=case_info,
            agent_runs=agent_runs,
            results_by_run=results_by_run,
        )
    )


@router.get("/cases", response_class=HTMLResponse)
async def case_list_page(
    q: str | None = Query(default=None),
    category: str | None = Query(default=None),
    status: str | None = Query(default=None),
    approval_status: str | None = Query(default=None),
    sort: str = Query(default="id_asc"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """用例列表：按页取用例后逐条补最新版本，默认 20 条以内避免查询放大。"""

    filters = {
        "category": category,
        "status": status,
        "approval_status": approval_status,
        "keyword": q,
    }
    cases = await case_service.list_cases(
        db, **filters, sort=sort, limit=limit, offset=offset
    )
    total = await case_service.count_cases(db, **filters)
    items = []
    for case in cases:
        latest = await db.scalar(
            select(EvalCaseVersion)
            .where(EvalCaseVersion.case_id == case.id)
            .order_by(EvalCaseVersion.version.desc())
            .limit(1)
        )
        items.append((case, latest))
    return HTMLResponse(
        content=ui_html.render_case_list(
            items,
            keyword=q,
            category=category,
            status=status,
            approval_status=approval_status,
            sort=sort,
            total=total,
            limit=limit,
            offset=offset,
        )
    )


@router.get("/cases/{case_id}", response_class=HTMLResponse)
async def case_detail_page(case_id: int, db: AsyncSession = Depends(get_db)):
    """用例详情：主体信息与全部版本内容。"""

    try:
        case = await case_service.get_case(db, case_id)
        versions = await case_service.list_versions(db, case_id)
    except case_service.CaseNotFoundError as exc:
        return _not_found(str(exc), "/ui/cases", "返回用例列表")
    return HTMLResponse(content=ui_html.render_case_detail(case, versions))


@router.get("/issues", response_class=HTMLResponse)
async def issue_list_page(
    q: str | None = Query(default=None),
    status: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    business_issue_type: str | None = Query(default=None),
    sort: str = Query(default="id_desc"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """问题列表：支持关键字搜索、过滤、排序与总数统计。"""

    filters = {
        "status": status,
        "severity": severity,
        "business_issue_type": business_issue_type,
        "keyword": q,
    }
    issues = await issue_service.list_issues(
        db, **filters, sort=sort, limit=limit, offset=offset
    )
    total = await issue_service.count_issues(db, **filters)
    return HTMLResponse(
        content=ui_html.render_issue_list(
            issues,
            keyword=q,
            status=status,
            severity=severity,
            business_issue_type=business_issue_type,
            sort=sort,
            total=total,
            limit=limit,
            offset=offset,
        )
    )


@router.get("/issues/{issue_id}", response_class=HTMLResponse)
async def issue_detail_page(issue_id: int, db: AsyncSession = Depends(get_db)):
    """问题详情：根因分析、证据与关联用例。"""

    try:
        issue = await issue_service.get_issue(db, issue_id)
        analyses = await issue_service.list_analyses(db, issue_id)
        evidence = await issue_service.list_evidence(db, issue_id)
        issue_cases = await issue_service.list_issue_cases(db, issue_id)
    except issue_service.IssueNotFoundError as exc:
        return _not_found(str(exc), "/ui/issues", "返回问题列表")
    return HTMLResponse(
        content=ui_html.render_issue_detail(issue, analyses, evidence, issue_cases)
    )
