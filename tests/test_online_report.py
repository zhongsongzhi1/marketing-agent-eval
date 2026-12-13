import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.cli import EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.evaluation.llm_judge import JudgeVerdict
from app.main import app


class FakeJudge:
    def __init__(self, verdict):
        self.verdict = verdict

    async def judge(self, **kwargs):
        return self.verdict


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(
        llm_judge,
        "get_llm_judge",
        lambda: FakeJudge(
            JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺")
        ),
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    await _cleanup()


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_issue where source_run_id in ("
                " select id from agent_run where run_code like 'ONLINE-RPT-%')"
            )
        )
        await session.execute(
            text(
                "delete from eval_result where agent_run_id in ("
                " select id from agent_run where run_code like 'ONLINE-RPT-%')"
            )
        )
        await session.execute(
            text("delete from agent_run where run_code like 'ONLINE-RPT-%'")
        )
        await session.commit()


async def _ingest(client, draft: str) -> tuple[int, str]:
    run_code = f"ONLINE-RPT-{uuid.uuid4().hex[:8]}"
    resp = await client.post(
        "/online/runs",
        json={
            "run_code": run_code,
            "input_data": {
                "channel": "WeChat",
                "product_code": "HOUSE_DECOR_001",
                "target_persona": "城市白领",
            },
            "output_data": {"draft": draft},
            "trace_id": f"wf-{run_code}",
            "duration_ms": 800,
        },
    )
    assert resp.status_code == 201
    return resp.json()["agent_run"]["id"], run_code


def _since(minutes: int = 10) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


async def test_report_renders_metrics_and_failed_runs(client):
    passing_id, passing_code = await _ingest(client, draft="装修贷款年化 3.6%")
    failing_id, failing_code = await _ingest(
        client, draft="<script>alert(1)</script>百分百下款，装修贷款"
    )
    for agent_run_id in (passing_id, failing_id):
        resp = await client.post(
            f"/online/runs/{agent_run_id}/evaluate", params={"include_llm": False}
        )
        assert resp.status_code == 200

    resp = await client.get(
        "/online/report", params={"since": _since(), "dimension": "product_code"}
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")

    body = resp.text
    assert "线上质量报告" in body
    assert "按 product_code 切片" in body
    assert "marketing_compliance" in body
    assert failing_code in body
    assert passing_code in body
    assert "百分百下款" in body
    # 线上文案属于外部输入，必须转义
    assert "&lt;script&gt;" in body
    assert "<script>alert(1)</script>" not in body


async def test_report_download_disposition(client):
    agent_run_id, _ = await _ingest(client, draft="装修贷款年化 3.6%")
    await client.post(
        f"/online/runs/{agent_run_id}/evaluate", params={"include_llm": False}
    )

    resp = await client.get(
        "/online/report", params={"since": _since(), "download": "true"}
    )
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]


async def test_cli_online_report_writes_file(client, tmp_path):
    agent_run_id, run_code = await _ingest(client, draft="百分百下款，装修贷款")
    await client.post(
        f"/online/runs/{agent_run_id}/evaluate", params={"include_llm": False}
    )

    out_path = tmp_path / "online.html"
    exit_code = await async_main(
        ["online-report", "--days", "1", "--out", str(out_path)]
    )
    assert exit_code == EXIT_PASSED
    assert out_path.exists()

    content = out_path.read_text(encoding="utf-8")
    assert "线上质量报告" in content
    assert run_code in content
