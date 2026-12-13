import json

import httpx
import pytest

from app.agent.loan_marketing_runner import (
    AgentExecutionError,
    LoanMarketingAgentRunner,
)
from app.core.config import settings

VARIANTS = [
    {
        "style": "理性专业",
        "content": "家装贷款 年化3.5% 额度30万 资金3天到位",
        "highlight_fields": ["interest_rate"],
        "is_compliant": True,
    },
    {
        "style": "情感共鸣",
        "content": "装修不必等，家装贷款3天到账",
        "highlight_fields": ["speed"],
        "is_compliant": True,
    },
]


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://agent"
    )


async def test_runner_maps_request_and_extracts_draft():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"workflow_id": "wf-123", "variants": VARIANTS}
        )

    runner = LoanMarketingAgentRunner(
        base_url="http://agent", client=_client(handler)
    )
    result = await runner.run(
        input_data={
            "product_code": "HOME_LOAN",
            "target_persona": "装修急用资金的白领",
            "scenario": "装修季",
            "selling_points": ["利率低", "放款快"],
            "channel": "SMS",
            "tone_score": 70,
        },
        product_data={"product_code": "HOME_LOAN"},
        config={},
    )

    assert captured["url"] == "http://agent/api/v1/generate"
    assert captured["body"] == {
        "product_code": "HOME_LOAN",
        "target_persona": "装修急用资金的白领",
        "scenario": "装修季",
        "selling_points": ["利率低", "放款快"],
        "channel": "SMS",
        "tone_score": 70,
        "extra_context": "",
        "session_id": None,
        "user_id": "evaluation-agent",
    }
    assert result.output_data["draft"] == VARIANTS[0]["content"]
    assert result.output_data["style"] == "理性专业"
    assert result.output_data["is_compliant"] is True
    assert len(result.output_data["variants"]) == 2
    assert result.trace_id == "wf-123"
    assert result.token_usage is None


async def test_runner_selects_variant_by_config():
    runner = LoanMarketingAgentRunner(
        client=_client(
            lambda request: httpx.Response(
                200, json={"workflow_id": "wf-1", "variants": VARIANTS}
            )
        )
    )
    result = await runner.run(
        input_data={"product_code": "HOME_LOAN"},
        product_data={},
        config={"variant_index": 1},
    )
    assert result.output_data["draft"] == VARIANTS[1]["content"]
    assert result.output_data["style"] == "情感共鸣"


async def test_runner_falls_back_to_product_snapshot():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"workflow_id": "wf-2", "variants": VARIANTS}
        )

    runner = LoanMarketingAgentRunner(client=_client(handler))
    await runner.run(
        input_data={"channel": "WeChat"},
        product_data={
            "product_code": "HOME_LOAN",
            "target_persona": "装修人群",
            "selling_points": ["额度高"],
        },
        config={},
    )
    assert captured["body"]["product_code"] == "HOME_LOAN"
    assert captured["body"]["target_persona"] == "装修人群"
    assert captured["body"]["selling_points"] == ["额度高"]


async def test_runner_requires_product_code():
    runner = LoanMarketingAgentRunner(
        client=_client(lambda request: httpx.Response(200, json={}))
    )
    with pytest.raises(AgentExecutionError, match="product_code"):
        await runner.run(input_data={}, product_data={}, config={})


async def test_runner_rejects_http_error():
    runner = LoanMarketingAgentRunner(
        client=_client(lambda request: httpx.Response(503, text="workflow engine not ready"))
    )
    with pytest.raises(AgentExecutionError, match="503"):
        await runner.run(
            input_data={"product_code": "HOME_LOAN"}, product_data={}, config={}
        )


async def test_runner_rejects_empty_variants():
    runner = LoanMarketingAgentRunner(
        client=_client(
            lambda request: httpx.Response(200, json={"workflow_id": "wf-3", "variants": []})
        )
    )
    with pytest.raises(AgentExecutionError, match="no variants"):
        await runner.run(
            input_data={"product_code": "HOME_LOAN"}, product_data={}, config={}
        )


def test_get_agent_runner_switches_implementation(monkeypatch):
    from app.agent.runner import StaticAgentRunner, get_agent_runner

    monkeypatch.setattr(settings, "AGENT_RUNNER", "static")
    assert isinstance(get_agent_runner(), StaticAgentRunner)

    monkeypatch.setattr(settings, "AGENT_RUNNER", "loan_marketing")
    assert isinstance(get_agent_runner(), LoanMarketingAgentRunner)
