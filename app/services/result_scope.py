"""评测结果口径：回放结果复用源运行的 case_run，聚合/门禁统计时必须排除。

离线结果可能没有 agent_run_id，NULL 必须保留，否则会误伤历史离线结果。
ORM 查询用 exclude_replay_results()，原生 SQL 片段用 NON_REPLAY_RESULT_SQL（结果表别名 r）。
"""

from sqlalchemy import or_, select

from app.models import AgentRun, EvalResult

RUN_MODE_REPLAY = "REPLAY"

NON_REPLAY_RESULT_SQL = (
    "(r.agent_run_id is null or r.agent_run_id not in "
    "(select id from agent_run where run_mode = 'REPLAY'))"
)


def replay_run_ids():
    return select(AgentRun.id).where(AgentRun.run_mode == RUN_MODE_REPLAY)


def exclude_replay_results():
    return or_(
        EvalResult.agent_run_id.is_(None),
        EvalResult.agent_run_id.not_in(replay_run_ids()),
    )
