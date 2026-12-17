"""看板数据装配：最近任务、任务通过率走势、线上指标、问题分布与变更记录。"""

from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import AgentChangeRecord, EvalIssue, EvalTask
from app.services import online_eval_service

RECENT_TASK_LIMIT = 10
RECENT_CHANGE_LIMIT = 5


def _rate(passed: int, total: int) -> float | None:
    return None if total <= 0 else round(passed / total, 4)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_dashboard(session: AsyncSession, *, days: int = 7) -> dict:
    """聚合看板数据；days 影响任务走势、线上指标与问题分布的时间窗。"""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    tasks = (await session.execute(select(EvalTask).order_by(EvalTask.id.desc()).limit(RECENT_TASK_LIMIT))).scalars().all()
    # 按 UTC 天截断，避免会话时区（如 Asia/Shanghai）造成日期错位
    utc_completed_at = EvalTask.completed_at.op("AT TIME ZONE")("UTC")
    daily = (await session.execute(select(func.date_trunc("day", utc_completed_at).label("day"), func.sum(EvalTask.passed_cases), func.sum(EvalTask.total_cases)).where(EvalTask.completed_at.is_not(None), EvalTask.completed_at >= since).group_by("day").order_by("day"))).all()
    by_status = (await session.execute(select(EvalIssue.status, func.count()).where(EvalIssue.created_at >= since).group_by(EvalIssue.status).order_by(EvalIssue.status))).all()
    by_severity = (await session.execute(select(EvalIssue.severity, func.count()).where(EvalIssue.created_at >= since).group_by(EvalIssue.severity).order_by(EvalIssue.severity))).all()
    changes = (await session.execute(select(AgentChangeRecord).order_by(AgentChangeRecord.id.desc()).limit(RECENT_CHANGE_LIMIT))).scalars().all()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"days": days, "since": since.isoformat()},
        "recent_tasks": [{"task_id": i.id, "task_code": i.task_code, "task_name": i.task_name, "status": i.status, "gate_status": i.gate_status, "pass_rate": _rate(i.passed_cases, i.total_cases), "completed_at": _iso(i.completed_at)} for i in tasks],
        "task_daily": [{"date": day.date().isoformat(), "passed": int(passed or 0), "total": int(total or 0), "pass_rate": _rate(int(passed or 0), int(total or 0))} for day, passed, total in daily],
        "online": await online_eval_service.summarize_online(session, since=since, dimension="product_code"),
        "issues": {"by_status": [{"status": s, "count": int(c)} for s, c in by_status], "by_severity": [{"severity": s, "count": int(c)} for s, c in by_severity], "total": sum(int(c) for _, c in by_status)},
        "changes": [{"change_code": i.change_code, "change_type": i.change_type, "object_type": i.object_type, "new_version": i.new_version, "created_at": _iso(i.created_at)} for i in changes],
    }
