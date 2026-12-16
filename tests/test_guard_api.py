import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.evaluation.evaluators import DEFAULT_FORBIDDEN_WORDS
from app.main import app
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


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    await _cleanup()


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


async def test_guard_decision_blank_text_config_and_500(client, monkeypatch):
    body = (
        await client.post("/online/guard", json={"text": BLOCKED_TEXT, "channel": "WeChat"})
    ).json()
    assert (
        body["allowed"],
        body["action"],
        body["risk_level"],
        body["agent_run_id"],
    ) == (False, "BLOCK", "HIGH", None)
    assert body["violations"][0]["metric"] == "marketing_compliance"

    for payload in ({"text": ""}, {"text": "   "}, {}):
        assert (await client.post("/online/guard", json=payload)).status_code == 422

    config = (await client.get("/online/guard/config")).json()
    assert config == {
        "enabled": True,
        "block_risk_level": "HIGH",
        "review_channel_max_chars": 70,
        "forbidden_word_count": len(DEFAULT_FORBIDDEN_WORDS),
    }

    async def _boom(*args, **kwargs):
        raise guard_service.GuardPersistError("database unavailable")

    monkeypatch.setattr(guard_service, "check_and_record", _boom)
    response = await client.post(
        "/online/guard", json={"text": BLOCKED_TEXT, "persist": True}
    )
    assert response.status_code == 500


async def test_guard_persist_idempotent_and_generated_run_code(client, monkeypatch):
    monkeypatch.setattr(
        guard_service,
        "generate_run_code",
        lambda: f"ONLINE-GUARD-TEST-{uuid.uuid4().hex[:8]}",
    )
    generated = (
        await client.post(
            "/online/guard",
            json={"text": SMS_LONG_TEXT, "channel": "SMS", "persist": True},
        )
    ).json()
    assert (generated["action"], generated["agent_run_id"] is not None) == (
        "REVIEW",
        True,
    )

    payload = {
        "text": BLOCKED_TEXT,
        "channel": "WeChat",
        "run_code": f"ONLINE-GUARD-TEST-{uuid.uuid4().hex[:8]}",
        "persist": True,
    }
    first = await client.post("/online/guard", json=payload)
    second = await client.post("/online/guard", json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()["agent_run_id"] == second.json()["agent_run_id"]

    async with AsyncSessionLocal() as session:
        row = (
            await session.execute(
                text("select run_code, run_mode from agent_run where id = :i"),
                {"i": generated["agent_run_id"]},
            )
        ).one()
        count = await session.scalar(
            text("select count(*) from eval_result where agent_run_id = :i"),
            {"i": first.json()["agent_run_id"]},
        )
    assert (row.run_code.startswith("ONLINE-GUARD-"), row.run_mode, count) == (
        True,
        "PRODUCTION",
        1,
    )
