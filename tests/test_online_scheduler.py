import uuid

import pytest
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.core.online_scheduler import OnlineEvalScheduler
from app.services import alert_service, online_eval_service


@pytest.fixture
async def cleanup():
    yield
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_result where agent_run_id in ("
                " select id from agent_run where run_code like 'ONLINE-SCH-%')"
            )
        )
        await session.execute(
            text("delete from agent_run where run_code like 'ONLINE-SCH-%'")
        )
        await session.commit()


async def _make_run(draft: str) -> int:
    async with AsyncSessionLocal() as session:
        run, _ = await online_eval_service.ingest_agent_run(
            session,
            run_code=f"ONLINE-SCH-{uuid.uuid4().hex[:8]}",
            input_data={"channel": "WeChat"},
            output_data={"draft": draft},
        )
        await session.commit()
        return run.id


async def test_scheduler_evaluates_pending_runs(cleanup):
    await _make_run("装修贷款年化 3.6%")

    scheduler = OnlineEvalScheduler(
        include_llm=False, batch_limit=10, alert_url=None
    )
    result = await scheduler.run_once()

    assert result["evaluated"] >= 1
    assert result["alerted"] is False
    assert scheduler.last_run is result


async def test_scheduler_sends_alert_over_threshold(cleanup, monkeypatch):
    await _make_run("百分百下款，零风险")

    sent: dict = {}

    async def fake_send_alert(url, payload, **kwargs):
        sent["url"] = url
        sent["payload"] = payload
        return {"status_code": 200}

    monkeypatch.setattr(alert_service, "send_alert", fake_send_alert)

    scheduler = OnlineEvalScheduler(
        include_llm=False,
        batch_limit=10,
        alert_url="http://hook",
        fail_rate_threshold=0.0,
        min_results=1,
    )
    result = await scheduler.run_once()

    assert result["alerted"] is True
    assert result["alert_error"] is None
    assert sent["url"] == "http://hook"
    assert "线上质量告警" in sent["payload"]["content"]["text"]
