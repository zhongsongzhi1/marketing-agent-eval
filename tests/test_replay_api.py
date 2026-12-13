import json
import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.agent.runner import StaticAgentRunner, get_agent_runner
from app.api import replays as replays_api
from app.cli import EXIT_ERROR, EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.evaluation.llm_judge import JudgeVerdict
from app.main import app


class FakeJudge:
    async def judge(self, **kwargs):
        return JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺可投放")


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    await _cleanup()


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = (
            "select id from agent_run where run_code like 'ONLINE-REPLAY-%'"
            " or source_run_id in (select id from agent_run where run_code like 'ONLINE-REPLAY-%')"
        )
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.commit()


async def _ingest(client: AsyncClient) -> int:
    resp = await client.post("/online/runs", json={"run_code": f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", "input_data": {"channel": "WeChat", "query": "装修贷款"}, "output_data": {"draft": "装修贷款年化 3.6%"}})
    assert resp.status_code == 201
    return resp.json()["agent_run"]["id"]


async def _failed_run_id() -> int:
    async with AsyncSessionLocal() as session:
        run_id = (
            await session.execute(
                text(
                    "insert into agent_run (run_code, run_mode, status)"
                    " values (:c, 'ONLINE', 'FAILED') returning id"
                ),
                {"c": f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}"},
            )
        ).scalar_one()
        await session.commit()
    return run_id


def _single_json_line(out: str) -> dict:
    lines = out.strip().splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


async def test_events_and_transcript_endpoints(client) -> None:
    agent_run_id = await _ingest(client)
    resp = await client.get(f"/runs/{agent_run_id}/events")
    assert resp.status_code == 200
    assert [item["event_type"] for item in resp.json()] == ["INPUT", "OUTPUT"]
    # limit 语义是「最后 N 条」且仍按 sequence 升序返回
    assert [item["sequence"] for item in (await client.get(f"/runs/{agent_run_id}/events?limit=1")).json()] == [2]

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": {"node": "rewrite"}, "node_name": "rewrite"})
    assert resp.status_code == 201
    assert resp.json()["sequence"] == 3
    assert [item["sequence"] for item in (await client.get(f"/runs/{agent_run_id}/events?limit=2")).json()] == [2, 3]

    body = (await client.get(f"/runs/{agent_run_id}/transcript")).json()
    assert body["agent_run"]["id"] == agent_run_id
    assert len(body["events"]) == 3
    assert body["ledger_hash"] is not None
    assert (await client.get("/runs/99999999/events")).status_code == 404


async def test_event_append_conflict_and_validation(client, monkeypatch) -> None:
    agent_run_id = await _ingest(client)

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "UNKNOWN", "payload": {}})
    assert resp.status_code == 400

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "", "payload": {}})
    assert resp.status_code == 422

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": "not-a-dict"})
    assert resp.status_code == 422

    # 账本 payload 规范化 JSON 超过 64KB 必须拒绝
    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": {"blob": "x" * 70000}})
    assert resp.status_code == 400
    assert "payload too large" in resp.json()["detail"]

    async def _conflict(*args, **kwargs):
        raise IntegrityError("insert into agent_event", {}, Exception("duplicate key"))

    with monkeypatch.context() as patch:
        patch.setattr(replays_api.transcript_service, "append_event", _conflict)
        resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": {"node": "rewrite"}})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "concurrent event append, retry"

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": {"node": "rewrite"}})
    assert resp.status_code == 201
    assert resp.json()["sequence"] == 3


async def test_replay_and_reproduce_endpoints(client, monkeypatch) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())
    agent_run_id = await _ingest(client)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner({"draft": "装修贷款年化 3.6%"})

    resp = await client.post(f"/runs/{agent_run_id}/replay")
    assert resp.status_code == 201
    body = resp.json()
    assert body["agent_run"]["run_mode"] == "REPLAY"
    assert body["agent_run"]["source_run_id"] == agent_run_id
    assert {item["metric_name"] for item in body["results"]} == {"marketing_compliance", "content_quality"}

    resp = await client.post(f"/runs/{body['agent_run']['id']}/reproduce")
    assert resp.status_code == 200
    assert resp.json()["consistent"] is True
    assert (await client.post("/runs/99999999/replay")).status_code == 404

    failed_run_id = await _failed_run_id()
    resp = await client.post(f"/runs/{failed_run_id}/replay")
    assert resp.status_code == 409


async def test_cli_replay_and_reproduce(client, monkeypatch, capsys) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())
    monkeypatch.setattr("app.cli.get_agent_runner", lambda: StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
    agent_run_id = await _ingest(client)

    assert await async_main(["replay", "--run-id", str(agent_run_id), "--json"]) == EXIT_PASSED
    payload = _single_json_line(capsys.readouterr().out)
    assert payload["status"] == "SUCCESS"

    assert await async_main(["reproduce", "--run-id", str(payload["agent_run_id"]), "--json"]) == EXIT_PASSED
    assert _single_json_line(capsys.readouterr().out)["consistent"] is True
    assert await async_main(["replay", "--run-id", "99999999", "--json"]) == EXIT_ERROR


async def test_cli_replay_failed_run_and_reproduce_mismatch(client, monkeypatch, capsys) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())
    agent_run_id = await _ingest(client)

    broken_runner = StaticAgentRunner({"draft": "装修贷款年化 3.6%"})

    async def _fail(**_: object) -> None:
        raise RuntimeError("agent 执行失败")

    monkeypatch.setattr(broken_runner, "run", _fail)
    monkeypatch.setattr("app.cli.get_agent_runner", lambda: broken_runner)
    assert await async_main(["replay", "--run-id", str(agent_run_id), "--json"]) == EXIT_ERROR
    failed_payload = _single_json_line(capsys.readouterr().out)
    assert failed_payload["status"] == "FAILED"

    monkeypatch.setattr("app.cli.get_agent_runner", lambda: StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
    assert await async_main(["replay", "--run-id", str(agent_run_id), "--json"]) == EXIT_PASSED
    replay_run_id = _single_json_line(capsys.readouterr().out)["agent_run_id"]
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "update eval_result set status = case when status = 'PASS' then 'FAIL' else 'PASS' end"
                " where agent_run_id=:run_id"
            ),
            {"run_id": replay_run_id},
        )
        await session.commit()

    assert await async_main(["reproduce", "--run-id", str(replay_run_id), "--json"]) == EXIT_ERROR
    assert _single_json_line(capsys.readouterr().out)["consistent"] is False
