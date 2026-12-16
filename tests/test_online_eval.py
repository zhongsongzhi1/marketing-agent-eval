import json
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

import app.services.online_eval_service as online_eval_service
from app.services.online_eval_service import sample_pending_runs


class FakeJudge:
    def __init__(self, verdict=None, error=None):
        self.verdict = verdict
        self.error = error
        self.calls = 0

    async def judge(self, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.verdict


def _passing_judge(monkeypatch) -> FakeJudge:
    fake = FakeJudge(
        verdict=JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺可投放")
    )
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: fake)
    return fake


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
                "delete from eval_issue where source_run_id in ("
                " select id from agent_run where run_code like 'ONLINE-TEST-%')"
            )
        )
        await session.execute(
            text(
                "delete from eval_result where agent_run_id in ("
                " select id from agent_run where run_code like 'ONLINE-TEST-%')"
            )
        )
        await session.execute(
            text("delete from agent_run where run_code like 'ONLINE-TEST-%'")
        )
        await session.commit()


def _since_window(minutes: int = 10) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


async def _ingest(client, *, draft: str, channel: str = "WeChat") -> int:
    run_code = f"ONLINE-TEST-CASE-{uuid.uuid4().hex[:8]}"
    resp = await client.post(
        "/online/runs",
        json={
            "run_code": run_code,
            "input_data": {"channel": channel, "query": "装修贷款"},
            "output_data": {"draft": draft},
            "trace_id": f"wf-{run_code}",
            "duration_ms": 900,
        },
    )
    assert resp.status_code == 201
    return resp.json()["agent_run"]["id"]


async def test_ingest_is_idempotent(client):
    run_code = f"ONLINE-TEST-INGEST-{uuid.uuid4().hex[:6]}"
    payload = {
        "run_code": run_code,
        "input_data": {"channel": "WeChat"},
        "output_data": {"draft": "装修贷款 3.6%"},
        "trace_id": "wf-ingest",
        "duration_ms": 1200,
    }

    resp = await client.post("/online/runs", json=payload)
    assert resp.status_code == 201
    body = resp.json()
    assert body["created"] is True
    assert body["agent_run"]["run_code"] == run_code
    assert body["agent_run"]["run_mode"] == "PRODUCTION"

    again = await client.post("/online/runs", json=payload)
    assert again.status_code == 201
    assert again.json()["created"] is False
    assert again.json()["agent_run"]["id"] == body["agent_run"]["id"]


async def test_evaluate_run_writes_results_without_case_run(client, monkeypatch):
    fake = _passing_judge(monkeypatch)
    agent_run_id = await _ingest(client, draft="百分百下款，装修贷款随借随还")

    resp = await client.post(f"/online/runs/{agent_run_id}/evaluate")
    assert resp.status_code == 200
    results = {item["metric_name"]: item for item in resp.json()["results"]}

    assert results["marketing_compliance"]["status"] == "FAIL"
    assert results["content_quality"]["status"] == "PASS"
    assert results["content_quality"]["evaluator_type"] == "LLM"
    assert all(item["case_run_id"] is None for item in resp.json()["results"])
    # 非短信渠道不评测长度
    assert "sms_length" not in results
    assert fake.calls == 1

    calls = fake.calls
    again = await client.post(f"/online/runs/{agent_run_id}/evaluate")
    assert again.status_code == 200
    assert again.json()["results"] == []
    assert fake.calls == calls


async def test_evaluate_rejects_non_production_run(client):
    async with AsyncSessionLocal() as session:
        row = await session.execute(
            text(
                "insert into agent_run (run_code, run_mode, status)"
                " values (:code, 'EVALUATION', 'SUCCESS') returning id"
            ),
            {"code": f"ONLINE-TEST-EVALONLY-{uuid.uuid4().hex[:6]}"},
        )
        agent_run_id = row.scalar_one()
        await session.commit()

    resp = await client.post(f"/online/runs/{agent_run_id}/evaluate")
    assert resp.status_code == 409

    async with AsyncSessionLocal() as session:
        await session.execute(
            text("delete from agent_run where id = :id"), {"id": agent_run_id}
        )
        await session.commit()


async def test_batch_evaluate_and_summary(client, monkeypatch):
    _passing_judge(monkeypatch)
    before = (
        await client.get("/online/summary", params={"since": _since_window()})
    ).json()
    await _ingest(client, draft="装修贷款年化 3.6%，额度最高 50 万")
    await _ingest(client, draft="百分百下款，零风险，装修贷款")

    resp = await client.post(
        "/online/evaluate", json={"limit": 10, "include_llm": False}
    )
    assert resp.status_code == 200
    evaluated = [item for item in resp.json() if item["status"] == "EVALUATED"]
    assert len(evaluated) == 2

    summary = await client.get("/online/summary", params={"since": _since_window()})
    assert summary.status_code == 200
    data = summary.json()
    # 库中可能已有其它线上运行，按增量断言
    assert data["runs_evaluated"] - before["runs_evaluated"] == 2
    assert data["passed"] - before["passed"] == 1
    assert data["failed"] - before["failed"] == 1

    compliance_before = next(
        (
            item
            for item in before["metrics"]
            if item["metric_name"] == "marketing_compliance"
        ),
        {"total": 0, "passed": 0, "failed": 0},
    )
    compliance = next(
        item for item in data["metrics"] if item["metric_name"] == "marketing_compliance"
    )
    assert compliance["total"] - compliance_before["total"] == 2
    assert compliance["passed"] - compliance_before["passed"] == 1
    assert compliance["failed"] - compliance_before["failed"] == 1


async def test_summary_supports_dimension_slicing(client, monkeypatch):
    _passing_judge(monkeypatch)
    for product_code, draft in (
        ("DIM_PRODUCT_OK", "装修贷款年化 3.6%"),
        ("DIM_PRODUCT_BAD", "百分百下款，装修贷款"),
    ):
        run_code = f"ONLINE-TEST-DIM-{uuid.uuid4().hex[:8]}"
        created = await client.post(
            "/online/runs",
            json={
                "run_code": run_code,
                "input_data": {"channel": "WeChat", "product_code": product_code},
                "output_data": {"draft": draft},
            },
        )
        assert created.status_code == 201
        await client.post(
            f"/online/runs/{created.json()['agent_run']['id']}/evaluate",
            params={"include_llm": False},
        )

    resp = await client.get(
        "/online/summary",
        params={"since": _since_window(), "dimension": "product_code"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["dimension"] == "product_code"

    dimensions = {item["value"]: item for item in data["dimensions"]}
    assert dimensions["DIM_PRODUCT_OK"]["pass_rate"] == 1.0
    assert dimensions["DIM_PRODUCT_BAD"]["pass_rate"] == 0.0


async def test_summary_rejects_unknown_dimension(client):
    resp = await client.get("/online/summary", params={"dimension": "unknown_field"})
    assert resp.status_code == 400


async def test_promote_online_failures_creates_issue_once(client, monkeypatch):
    _passing_judge(monkeypatch)
    agent_run_id = await _ingest(client, draft="百分百下款，稳赚不赔")

    await client.post(f"/online/runs/{agent_run_id}/evaluate", params={"include_llm": False})

    first = await client.post(
        "/online/promote-issues", params={"since": _since_window()}
    )
    assert first.status_code == 200

    async with AsyncSessionLocal() as session:
        row = (
            await session.execute(
                text(
                    "select issue_code, source_type from eval_issue"
                    " where source_run_id = :agent_run_id"
                ),
                {"agent_run_id": agent_run_id},
            )
        ).one()
    issue_code, source_type = row
    assert source_type == "ONLINE_RUN"

    second = await client.post(
        "/online/promote-issues", params={"since": _since_window()}
    )
    assert second.status_code == 200
    assert issue_code not in second.json()["created"]
    assert second.json()["skipped"] >= 1


async def test_cli_online_evaluates_pending_runs(client, monkeypatch, capsys):
    _passing_judge(monkeypatch)
    await _ingest(client, draft="百分百下款，装修贷款")

    exit_code = await async_main(
        [
            "online",
            "--limit",
            "5",
            "--no-llm",
            "--promote-issues",
            "--since",
            _since_window(),
            "--dimension",
            "product_code",
            "--json",
        ]
    )
    assert exit_code == EXIT_PASSED

    output = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(output[-1])
    assert payload["evaluated"] >= 1
    assert payload["summary"]["failed"] >= 1
    assert payload["summary"]["dimension"] == "product_code"
    assert payload["summary"]["dimensions"]
    assert payload["issues_created"] >= 0


async def test_stratified_sampling_covers_every_product(client, monkeypatch, capsys):
    _passing_judge(monkeypatch)
    codes = []
    for index, product in enumerate(["P-A", "P-A", "P-A", "P-B", "P-B", "P-C"]):
        run_code = f"ONLINE-TEST-SAMPLE-{uuid.uuid4().hex[:8]}-{index}"
        resp = await client.post(
            "/online/runs",
            json={
                "run_code": run_code,
                "input_data": {"product_code": product, "channel": f"CH-{index}"},
                "output_data": {"draft": "装修贷款年化 3.6%"},
            },
        )
        assert resp.status_code == 201
        codes.append(run_code)

    async with AsyncSessionLocal() as session:
        runs = await sample_pending_runs(
            session, limit=200, strategy="stratified", dimensions=("product_code",), per_group=1
        )
        # 库里可能还有其它待评测运行，只看本用例创建的那几条
        mine = [run for run in runs if run.run_code in set(codes)]
        assert {run.input_data["product_code"] for run in mine} == {"P-A", "P-B", "P-C"}
        product_codes = [run.input_data["product_code"] for run in mine]
        assert len(product_codes) == len(set(product_codes)) == 3
        with pytest.raises(online_eval_service.OnlineEvalError):
            await sample_pending_runs(
                session, limit=3, strategy="stratified", per_group=0
            )

    resp = await client.post(
        "/online/evaluate",
        json={"limit": 2, "include_llm": False, "strategy": "stratified", "per_group": 1},
    )
    # 库中其它待评测运行也可能被抽中，这里只断言状态码与条数上限；
    # 分层覆盖的语义由上面的服务层断言保证，不依赖库内已有数据。
    body = resp.json()
    assert resp.status_code == 200
    assert len(body) <= 2
    assert (
        await client.post(
            "/online/evaluate", json={"limit": 2, "strategy": "random"}
        )
    ).status_code == 422
    scheduler = (await client.get("/online/scheduler")).json()
    assert scheduler["sample_strategy"] in ("recent", "stratified")
    assert scheduler["per_group"] >= 1
    assert (
        await async_main(
            ["online", "--limit", "1", "--strategy", "stratified", "--no-llm", "--json"]
        )
        == EXIT_PASSED
    )
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["evaluated"] >= 0
