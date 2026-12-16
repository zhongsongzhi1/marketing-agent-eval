"""只读浏览页面：服务端渲染任务、用例、问题的列表与详情，不提供任何写操作。"""

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models import EvalCase, EvalCaseVersion, EvalDataset, EvalIssue, EvalTask
from app.reporting import ui_html
from app.services import case_service, issue_service, task_service

router = APIRouter(prefix="/ui", tags=["UI"])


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
    status: str | None = Query(default=None),
    evaluation_mode: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """任务列表：过滤条件原样交给任务服务，页面只负责渲染。"""

    tasks = await task_service.list_tasks(
        db,
        status=status,
        evaluation_mode=evaluation_mode,
        limit=limit,
        offset=offset,
    )
    return HTMLResponse(
        content=ui_html.render_task_list(
            tasks,
            status=status,
            evaluation_mode=evaluation_mode,
            limit=limit,
            offset=offset,
        )
    )


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
async def task_detail_page(task_id: int, db: AsyncSession = Depends(get_db)):
    """任务详情：元数据、聚合计数、配置快照与 HTML 报告入口。"""

    try:
        task = await task_service.get_task(db, task_id)
    except task_service.TaskNotFoundError as exc:
        return _not_found(str(exc), "/ui/tasks", "返回任务列表")
    return HTMLResponse(content=ui_html.render_task_detail(task))


@router.get("/cases", response_class=HTMLResponse)
async def case_list_page(
    category: str | None = Query(default=None),
    status: str | None = Query(default=None),
    approval_status: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """用例列表：按页取用例后逐条补最新版本，默认 20 条以内避免查询放大。"""

    cases = await case_service.list_cases(
        db,
        category=category,
        status=status,
        approval_status=approval_status,
        limit=limit,
        offset=offset,
    )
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
            category=category,
            status=status,
            approval_status=approval_status,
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
    status: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    business_issue_type: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """问题列表：状态、严重度与业务类型过滤。"""

    issues = await issue_service.list_issues(
        db,
        status=status,
        severity=severity,
        business_issue_type=business_issue_type,
        limit=limit,
        offset=offset,
    )
    return HTMLResponse(
        content=ui_html.render_issue_list(
            issues,
            status=status,
            severity=severity,
            business_issue_type=business_issue_type,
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
