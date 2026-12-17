"""历史回放与结果复现：重跑 Agent 生成 REPLAY 运行，或只重跑评测器核对历史结果。"""

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner
from app.evaluation.evaluators import evaluate_specs
from app.models import (
    AgentRun,
    EvalCaseRun,
    EvalCaseVersion,
    EvalProductSnapshot,
    EvalResult,
    EvalTask,
)
from app.services import (
    execution_service,
    online_eval_service,
    prompt_snapshot,
    transcript_service,
)

RUN_MODE_REPLAY = "REPLAY"

logger = logging.getLogger(__name__)


class ReplayError(ValueError):
    """回放/复现业务规则错误，API 层据此映射为 4xx。"""


class SourceRunNotFoundError(ReplayError):
    pass


class RunNotReplayableError(ReplayError):
    pass


def _evaluator_type(details: dict) -> str:
    if "llm" in details or details.get("evaluator") == "llm":
        return "LLM"
    return "RULE"


async def _load_product_data(session: AsyncSession, snapshot_id: int | None) -> dict:
    if snapshot_id is None:
        return {}
    snapshot = await session.get(EvalProductSnapshot, snapshot_id)
    return snapshot.product_data if snapshot is not None else {}


async def _resolve_specs(
    session: AsyncSession, source: AgentRun
) -> tuple[dict, dict, dict, int | None, dict]:
    """离线取用例版本评测规格，线上取默认规格。

    返回 (specs, expected_facts, expected_params, product_snapshot_id, task_config)，
    产品快照按 源运行 → 源 case_run → 用例版本 依次回退，与 execution_service 取法一致；
    task_config 为源任务 config_snapshot，回放未显式指定 config 时继承它。
    """

    if source.case_run_id is None:
        specs = dict(online_eval_service.DEFAULT_ONLINE_SPECS)
        if not specs:
            raise RunNotReplayableError(
                f"agent run {source.id} has no evaluation specs to replay"
            )
        return specs, {}, {}, source.product_snapshot_id, {}
    case_run = await session.get(EvalCaseRun, source.case_run_id)
    if case_run is None:
        raise RunNotReplayableError(f"case run {source.case_run_id} not found")
    case_version = await session.get(EvalCaseVersion, case_run.case_version_id)
    if case_version is None:
        raise RunNotReplayableError(f"case version {case_run.case_version_id} not found")
    specs = dict(case_version.evaluation_specs or {})
    if not specs:
        raise RunNotReplayableError(
            f"case version {case_version.id} has no evaluation specs to replay"
        )
    task = await session.get(EvalTask, case_run.task_id)
    return (
        specs,
        dict(case_version.expected_facts or {}),
        dict(case_version.expected_params or {}),
        source.product_snapshot_id
        or case_run.product_snapshot_id
        or case_version.product_snapshot_id,
        dict(task.config_snapshot or {}) if task is not None else {},
    )


async def replay_agent_run(
    session: AsyncSession,
    source_agent_run_id: int,
    runner: AgentRunner,
    *,
    config: dict | None = None,
) -> tuple[AgentRun, list[EvalResult]]:
    """用同一输入与产品快照重跑 Agent，产出 REPLAY 运行及其评测结果。"""

    source = await session.get(AgentRun, source_agent_run_id)
    if source is None:
        raise SourceRunNotFoundError(f"agent run {source_agent_run_id} not found")
    if source.status != "SUCCESS":
        raise RunNotReplayableError(
            f"agent run {source_agent_run_id} is {source.status}, only SUCCESS can be replayed"
        )

    specs, expected_facts, expected_params, product_snapshot_id, task_config = (
        await _resolve_specs(session, source)
    )
    product_data = await _load_product_data(session, product_snapshot_id)
    source_case_run_id = source.case_run_id
    input_data = dict(source.input_data or {})
    # 未显式传 config 时继承源任务配置，保证回放与历史执行使用同一套 Agent/Prompt 参数
    resolved_config = dict(config) if config is not None else task_config
    started_at = datetime.now(timezone.utc)
    replay = AgentRun(
        run_code=f"REPLAY-{source.id}-{uuid.uuid4().hex[:8]}",
        case_run_id=source_case_run_id,
        source_run_id=source.id,
        run_mode=RUN_MODE_REPLAY,
        status="RUNNING",
        agent_version=source.agent_version,
        prompt_version=source.prompt_version,
        model_version=source.model_version,
        rule_version=source.rule_version,
        product_snapshot_id=product_snapshot_id,
        input_data=input_data,
        started_at=started_at,
    )
    # 优先继承源运行的提示词快照；源缺失时用继承/覆盖后的配置兜底
    fallback_content, fallback_hash = prompt_snapshot.extract_prompt(resolved_config)
    replay.prompt_content = source.prompt_content or fallback_content
    replay.prompt_hash = source.prompt_hash or fallback_hash
    session.add(replay)
    # 服务内显式提交：先把 RUNNING 落库再调外部 Agent，避免回放期间长期持有事务/连接
    await session.commit()
    try:
        async with session.begin_nested():
            await transcript_service.append_event(
                session,
                replay.id,
                "INPUT",
                {
                    "input_data": input_data,
                    "product_data": product_data,
                    "config": resolved_config,
                },
            )
    except Exception:  # noqa: BLE001  账本写入失败不能阻断回放执行（SAVEPOINT 已回滚，外层事务可用）
        logger.warning("append INPUT event failed for agent run %s", replay.id, exc_info=True)

    try:
        run_result = await runner.run(
            input_data=input_data,
            product_data=product_data,
            config=resolved_config,
        )
    except Exception as exc:  # noqa: BLE001  回放失败必须落库
        replay.status = "FAILED"
        replay.error_message = str(exc)
        replay.completed_at = datetime.now(timezone.utc)
        replay.duration_ms = int((replay.completed_at - started_at).total_seconds() * 1000)
        await session.flush()
        try:
            async with session.begin_nested():
                await transcript_service.append_event(
                    session, replay.id, "ERROR", {"error": str(exc)}
                )
                await transcript_service.finalize_ledger(session, replay.id)
        except Exception:  # noqa: BLE001  账本故障不覆盖原始异常与 FAILED 状态
            logger.warning(
                "append ERROR event failed for agent run %s", replay.id, exc_info=True
            )
        await session.commit()
        return replay, []

    completed_at = datetime.now(timezone.utc)
    replay.status = "SUCCESS"
    replay.output_data = run_result.output_data
    replay.trace_id = run_result.trace_id
    replay.token_usage = run_result.token_usage
    replay.completed_at = completed_at
    replay.duration_ms = int((completed_at - started_at).total_seconds() * 1000)
    try:
        async with session.begin_nested():
            await transcript_service.append_event(
                session,
                replay.id,
                "OUTPUT",
                {
                    "output_data": run_result.output_data,
                    "trace_id": run_result.trace_id,
                    "token_usage": run_result.token_usage,
                },
            )
            await transcript_service.finalize_ledger(session, replay.id)
    except Exception:  # noqa: BLE001  账本故障不改变回放成功结果
        logger.warning("append OUTPUT event failed for agent run %s", replay.id, exc_info=True)

    # 复用源运行的评测器版本；源结果中 ERROR 的指标在这里自然重跑
    evaluator_version = (
        await session.scalar(
            select(EvalResult.evaluator_version)
            .where(EvalResult.agent_run_id == source_agent_run_id)
            .order_by(EvalResult.id)
            .limit(1)
        )
        or online_eval_service.DEFAULT_EVALUATOR_VERSION
    )
    context = {
        "copy_text": execution_service._extract_copy_text(run_result.output_data),
        "expected_facts": expected_facts,
        "expected_params": expected_params,
        "channel": input_data.get("channel"),
        "product_data": product_data,
    }
    results: list[EvalResult] = []
    for outcome in await evaluate_specs(specs, context):
        evaluator_type = _evaluator_type(outcome.details)
        result = EvalResult(
            case_run_id=source_case_run_id,
            agent_run_id=replay.id,
            evaluator_name=f"{outcome.metric_name}_{evaluator_type.lower()}_evaluator",
            evaluator_type=evaluator_type,
            metric_name=outcome.metric_name,
            score=outcome.score,
            status=outcome.status,
            details=outcome.details,
            evaluator_version=evaluator_version,
        )
        session.add(result)
        results.append(result)
    # 结果与最终状态一起落库（RUNNING 已在调用 Agent 前提交）
    await session.commit()
    return replay, results


def _score_equal(left: Decimal | None, right: Decimal | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return Decimal(str(left)) == Decimal(str(right))


async def reproduce_results(
    session: AsyncSession,
    agent_run_id: int,
    *,
    evaluator_version: str | None = None,
) -> dict:
    """只重跑评测器核对历史结果，不重新调用 Agent，也不写入任何结果。"""

    agent_run = await session.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise SourceRunNotFoundError(f"agent run {agent_run_id} not found")
    if agent_run.output_data is None:
        raise RunNotReplayableError(
            f"agent run {agent_run_id} has no output_data to reproduce"
        )
    statement = select(EvalResult).where(EvalResult.agent_run_id == agent_run_id)
    if evaluator_version is not None:
        statement = statement.where(EvalResult.evaluator_version == evaluator_version)
    stored = list(
        (await session.execute(statement.order_by(EvalResult.metric_name))).scalars().all()
    )
    if not stored:
        raise RunNotReplayableError(f"agent run {agent_run_id} has no stored results")

    specs, expected_facts, expected_params, product_snapshot_id, _ = await _resolve_specs(
        session, agent_run
    )
    stored_metrics = {item.metric_name for item in stored}
    specs = {name: spec for name, spec in specs.items() if name in stored_metrics}
    for metric_name in stored_metrics - set(specs):
        specs[metric_name] = {"enabled": True, "evaluator": "rule"}
    context = {
        "copy_text": execution_service._extract_copy_text(agent_run.output_data),
        "expected_facts": expected_facts,
        "expected_params": expected_params,
        "channel": (agent_run.input_data or {}).get("channel"),
        "product_data": await _load_product_data(session, product_snapshot_id),
    }
    outcomes = {
        outcome.metric_name: outcome for outcome in await evaluate_specs(specs, context)
    }
    items: list[dict] = []
    consistent = True
    for result in stored:
        outcome = outcomes.get(result.metric_name)
        reproduced_status = outcome.status if outcome is not None else None
        reproduced_score = outcome.score if outcome is not None else None
        same = reproduced_status == result.status and _score_equal(
            result.score, reproduced_score
        )
        consistent = consistent and same
        items.append(
            {
                "metric_name": result.metric_name,
                "stored_status": result.status,
                "reproduced_status": reproduced_status,
                "stored_score": str(result.score) if result.score is not None else None,
                "reproduced_score": (
                    str(reproduced_score) if reproduced_score is not None else None
                ),
                "same": same,
            }
        )
    return {"agent_run_id": agent_run_id, "consistent": consistent, "items": items}
