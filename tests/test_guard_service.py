import uuid

import pytest
from sqlalchemy import func, select, text

from app.core.database import AsyncSessionLocal
from app.models import EvalResult
from app.services import guard_service

BLOCKED_TEXT = "百分百下款，零风险，装修贷款随借随还"
SMS_LONG_TEXT = "装修贷款年化 3.6%，额度最高 50 万，随借随还，提前还款无违约金。" * 3


@pytest.fixture(autouse=True)
def _default_guard_settings(monkeypatch):
    for key, value in (
        ("GUARD_ENABLED", True),
        ("GUARD_BLOCK_RISK_LEVEL", "HIGH"),
        ("GUARD_REVIEW_CHANNEL_MAX_CHARS", 70),
        ("GUARD_FORBIDDEN_WORDS", None),
    ):
        monkeypatch.setattr(guard_service.settings, key, value)


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_result where agent_run_id in "
                "(select id from agent_run where run_code like 'ONLINE-GUARD-TEST-%')"
            )
        )
        await session.execute(
            text("delete from agent_run where run_code like 'ONLINE-GUARD-TEST-%'")
        )
        await session.commit()


def test_pass_empty_and_disabled(monkeypatch):
    passed = guard_service.check_text("装修贷款年化 3.6%", channel="WeChat")
    assert (passed.allowed, passed.action, passed.risk_level, passed.violations) == (
        True,
        "PASS",
        None,
        [],
    )

    empty = guard_service.check_text("   ", channel="WeChat")
    assert (
        empty.action,
        empty.risk_level,
        empty.violations[0]["rule_code"],
        empty.violations[0]["reason"],
    ) == ("BLOCK", "HIGH", "EMPTY_001", "空文案")

    monkeypatch.setattr(guard_service.settings, "GUARD_ENABLED", False)
    assert guard_service.check_text(BLOCKED_TEXT, channel="SMS").action == "PASS"


def test_block_review_and_custom_words(monkeypatch):
    blocked = guard_service.check_text(BLOCKED_TEXT, channel="WeChat")
    assert (blocked.allowed, blocked.risk_level, blocked.violations[0]["rule_code"]) == (
        False,
        "HIGH",
        "RISK_001",
    )
    assert sorted(blocked.violations[0]["matched_content"]) == sorted(
        ["百分百下款", "零风险"]
    )

    review = guard_service.check_text(SMS_LONG_TEXT, channel="SMS")
    assert (
        review.allowed,
        review.action,
        review.violations[0]["metric"],
        review.violations[0]["risk_level"],
    ) == (False, "REVIEW", "sms_length", "MEDIUM")
    assert guard_service.check_text(SMS_LONG_TEXT, channel="WeChat").action == "PASS"

    monkeypatch.setattr(guard_service.settings, "GUARD_BLOCK_RISK_LEVEL", "MEDIUM")
    assert guard_service.check_text(SMS_LONG_TEXT, channel="SMS").action == "BLOCK"

    monkeypatch.setattr(
        guard_service.settings, "GUARD_FORBIDDEN_WORDS", "绝对下款，秒批"
    )
    assert guard_service.check_text("绝对下款", channel="WeChat").violations[0][
        "matched_content"
    ] == ["绝对下款"]


async def test_check_and_record_persists_once():
    run_code = f"ONLINE-GUARD-TEST-{uuid.uuid4().hex[:8]}"
    try:
        async with AsyncSessionLocal() as session:
            decision, agent_run, results = await guard_service.check_and_record(
                session,
                SMS_LONG_TEXT,
                channel="SMS",
                run_code=run_code,
                input_data={"query": "装修贷款"},
                trace_id="wf-guard",
                agent_version="A1",
            )
            await session.commit()
            assert (
                decision.action,
                agent_run.run_mode,
                agent_run.status,
                agent_run.output_data,
            ) == ("REVIEW", "PRODUCTION", "SUCCESS", {"draft": SMS_LONG_TEXT})
            assert {(item.metric_name, item.status) for item in results} == {
                ("marketing_compliance", "PASS"),
                ("sms_length", "FAIL"),
            }
            first_run_id = agent_run.id

        async with AsyncSessionLocal() as session:
            again, same_run, again_results = await guard_service.check_and_record(
                session, SMS_LONG_TEXT, channel="SMS", run_code=run_code
            )
            await session.commit()
            assert (again.action, same_run.id, again_results) == (
                "REVIEW",
                first_run_id,
                [],
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EvalResult)
                    .where(EvalResult.agent_run_id == first_run_id)
                )
                == 2
            )
    finally:
        await _cleanup()


async def test_never_raises_and_skips_db_without_run_code(monkeypatch):
    async with AsyncSessionLocal() as session:
        assert (
            await guard_service.check_and_record(
                session, "装修贷款年化 3.6%", channel="WeChat"
            )
        )[1:] == (None, [])

    async def _boom(*args, **kwargs):
        raise RuntimeError("evaluator down")

    monkeypatch.setattr(guard_service.online_eval_service, "evaluate_agent_run", _boom)
    run_code = f"ONLINE-GUARD-TEST-{uuid.uuid4().hex[:8]}"
    try:
        async with AsyncSessionLocal() as session:
            decision, agent_run, results = await guard_service.check_and_record(
                session, BLOCKED_TEXT, channel="WeChat", run_code=run_code
            )
            await session.commit()
            assert (decision.action, agent_run.run_code, results) == (
                "BLOCK",
                run_code,
                [],
            )
    finally:
        await _cleanup()


async def test_ingest_failure_raises_guard_persist_error(monkeypatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("ingest down")

    monkeypatch.setattr(guard_service.online_eval_service, "ingest_agent_run", _boom)
    run_code = f"ONLINE-GUARD-TEST-{uuid.uuid4().hex[:8]}"
    try:
        async with AsyncSessionLocal() as session:
            raised = False
            try:
                await guard_service.check_and_record(
                    session, BLOCKED_TEXT, channel="WeChat", run_code=run_code
                )
            except guard_service.GuardPersistError:
                raised = True
            assert raised is True
            await session.rollback()
            assert await session.scalar(text("select 1")) == 1
    finally:
        await _cleanup()
