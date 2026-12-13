"""看板接口：服务端渲染 HTML 与 JSON 摘要。"""

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.reporting.dashboard_html import render_dashboard_html
from app.services import dashboard_service

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get("", response_class=HTMLResponse)
async def dashboard_page(days: int = Query(default=7, ge=1, le=90), db: AsyncSession = Depends(get_db)):
    """看板 HTML：最近任务、通过率走势、线上指标、问题分布。"""

    return HTMLResponse(content=render_dashboard_html(await dashboard_service.build_dashboard(db, days=days)))


@router.get("/summary")
async def dashboard_summary(days: int = Query(default=7, ge=1, le=90), db: AsyncSession = Depends(get_db)):
    """看板 JSON 摘要，供外部系统轮询。"""

    return await dashboard_service.build_dashboard(db, days=days)
