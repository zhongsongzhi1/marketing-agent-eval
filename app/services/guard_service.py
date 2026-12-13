"""线上实时质量闸门：同步规则检查（合规 + 渠道长度），只跑规则、不调 LLM。"""

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.evaluation.evaluators import DEFAULT_FORBIDDEN_WORDS, evaluate_specs_sync
from app.models import AgentRun, EvalResult
from app.services import online_eval_service

ACTION_PASS, ACTION_BLOCK, ACTION_REVIEW = "PASS", "BLOCK", "REVIEW"

RISK_ORDER = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}

logger = logging.getLogger("app.guard")


class GuardPersistError(ValueError):
    """审计落库失败；规则结论仍可用，API 层据此返回 500。"""


@dataclass
class GuardDecision:
    allowed: bool
    action: str
    risk_level: str | None
    violations: list[dict] = field(default_factory=list)
    latency_ms: float = 0.0


def forbidden_words() -> list[str]:
    raw = (settings.GUARD_FORBIDDEN_WORDS or "").replace("，", ",")
    return [item.strip() for item in raw.split(",") if item.strip()] or list(
        DEFAULT_FORBIDDEN_WORDS
    )


def rule_specs() -> dict[str, dict]:
    return {
        "marketing_compliance": {
            "enabled": True,
            "evaluator": "rule",
            "config": {"forbidden_words": forbidden_words()},
        },
        "sms_length": {
            "enabled": True,
            "evaluator": "rule",
            "config": {"max_chars": int(settings.GUARD_REVIEW_CHANNEL_MAX_CHARS)},
        },
    }


def guard_config() -> dict:
    return {
        "enabled": bool(settings.GUARD_ENABLED),
        "block_risk_level": str(settings.GUARD_BLOCK_RISK_LEVEL).upper(),
        "review_channel_max_chars": int(settings.GUARD_REVIEW_CHANNEL_MAX_CHARS),
        "forbidden_word_count": len(forbidden_words()),
    }


def _risk_rank(level: str | None) -> int:
    return RISK_ORDER.get(str(level or "").upper(), 0)


def _violation(outcome, text: str) -> dict | None:
    if outcome.status != "FAIL":
        return None
    details = outcome.details or {}
    if outcome.metric_name == "marketing_compliance":
        return {
            "rule_code": "RISK_001",
            "metric": outcome.metric_name,
            "matched_content": [
                str(word) for word in details.get("matched_content") or []
            ],
            "risk_level": "HIGH",
            "reason": details.get("reason") or "检测到违规营销表达",
        }
    return {
        "rule_code": "LEN_001",
        "metric": outcome.metric_name,
        "matched_content": [text],
        "risk_level": "MEDIUM",
        "reason": details.get("reason") or "渠道文案超长",
    }


def check_text(text: str, *, channel: str | None = None) -> GuardDecision:
    """禁用词命中 BLOCK，渠道超长 REVIEW，其余 PASS。"""

    started = time.perf_counter()
    elapsed = lambda: round((time.perf_counter() - started) * 1000, 3)  # noqa: E731
    if not settings.GUARD_ENABLED:
        return GuardDecision(True, ACTION_PASS, None, [], elapsed())
    if not text or not text.strip():
        empty = {
            "rule_code": "EMPTY_001",
            "metric": "input_text",
            "matched_content": [],
            "risk_level": "HIGH",
            "reason": "空文案",
        }
        return GuardDecision(False, ACTION_BLOCK, "HIGH", [empty], elapsed())

    context = {
        "copy_text": text,
        "expected_facts": {},
        "expected_params": {},
        "channel": channel,
        "product_data": {},
    }
    violations = [
        item
        for item in (
            _violation(outcome, text)
            for outcome in evaluate_specs_sync(rule_specs(), context)
        )
        if item is not None
    ]
    risk_level = max(
        (item["risk_level"] for item in violations), key=_risk_rank, default=None
    )
    threshold = RISK_ORDER.get(
        str(settings.GUARD_BLOCK_RISK_LEVEL).upper(), RISK_ORDER["HIGH"]
    )
    action = (
        ACTION_BLOCK
        if _risk_rank(risk_level) >= threshold
        else (ACTION_REVIEW if violations else ACTION_PASS)
    )
    return GuardDecision(action == ACTION_PASS, action, risk_level, violations, elapsed())


async def check_and_record(
    session: AsyncSession,
    text: str,
    *,
    channel: str | None = None,
    run_code: str | None = None,
    input_data: dict | None = None,
    trace_id: str | None = None,
    agent_version: str | None = None,
) -> tuple[GuardDecision, AgentRun | None, list[EvalResult]]:
    """run_code 非空时顺带落一条 PRODUCTION 运行与规则结果，否则只给结论。"""

    decision = check_text(text, channel=channel)
    if not run_code:
        return decision, None, []

    run_input = {"channel": channel, **(input_data or {})}
    try:
        agent_run, _ = await online_eval_service.ingest_agent_run(
            session,
            run_code=run_code,
            status="SUCCESS",
            input_data={
                key: value for key, value in run_input.items() if value is not None
            },
            output_data={"draft": text},
            trace_id=trace_id,
            agent_version=agent_version,
        )
    except Exception as exc:  # noqa: BLE001  落库失败交由 API 映射 500
        logger.exception("guard persist failed", extra={"run_code": run_code})
        raise GuardPersistError(f"guard persist failed for {run_code}: {exc}") from exc

    try:
        # SAVEPOINT 隔离：评测若因 DB 层错误失败（如 flush 异常），只回滚到保存点，
        # 避免 session 进入 aborted 状态导致调用方后续 commit 抛 PendingRollbackError；
        # 已落库的运行记录保留，闸门降级承诺才成立。
        async with session.begin_nested():
            results = await online_eval_service.evaluate_agent_run(
                session, agent_run.id, specs=rule_specs()
            )
    except Exception:  # noqa: BLE001  评测失败不影响闸门结论，运行记录已落库
        logger.exception("guard evaluate failed", extra={"run_code": run_code})
        return decision, agent_run, []
    return decision, agent_run, results


def generate_run_code() -> str:
    return f"ONLINE-GUARD-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
