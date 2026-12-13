from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.reporting.html import render_report_html
from app.services import report_service
from app.services.report_service import ReportNotFoundError

router = APIRouter(tags=["Reports"])


@router.get("/tasks/{task_id}/report", response_class=HTMLResponse)
async def task_report(
    task_id: int,
    include_trend: bool = True,
    download: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """生成自包含 HTML 评测报告；download=true 时作为附件下载。"""

    try:
        report = await report_service.build_task_report(db, task_id, include_trend)
    except ReportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    headers = None
    if download:
        headers = {
            "Content-Disposition": f'attachment; filename="task-{task_id}-report.html"'
        }
    return HTMLResponse(content=render_report_html(report), headers=headers)
