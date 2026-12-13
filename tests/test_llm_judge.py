import json
from decimal import Decimal

import httpx
import pytest

from app.evaluation import llm_judge
from app.evaluation.evaluators import ERROR, FAIL, PASS, evaluate_specs
from app.evaluation.llm_judge import JudgeError, JudgeVerdict, OpenAICompatibleJudge


def _transport(response_factory):
    def handler(request: httpx.Request) -> httpx.Response:
        return response_factory(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm")


def _chat_response(content: str) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": content}}]}
    )


async def test_judge_parses_pass_verdict():
    client = _transport(
        lambda request: _chat_response(
            json.dumps({"pass": True, "score": 0.9, "reason": "画像贴合"})
        )
    )
    judge = OpenAICompatibleJudge(
        base_url="http://llm", api_key="test-key", model="demo", client=client
    )

    verdict = await judge.judge(
        metric="persona_match",
        rubric="是否贴合画像",
        copy_text="灵活周转，适合装修急用",
        expected={},
        product_data={},
    )
    assert verdict.status == "PASS"
    assert verdict.score == Decimal("0.9000")
    assert verdict.reason == "画像贴合"


async def test_judge_derives_status_from_score():
    client = _transport(
        lambda request: _chat_response(json.dumps({"score": 0.2, "reason": "过于笼统"}))
    )
    judge = OpenAICompatibleJudge(base_url="http://llm", api_key="k", client=client)
    verdict = await judge.judge(
        metric="content_quality",
        rubric="是否通顺",
        copy_text="文案",
        expected={},
        product_data={},
    )
    assert verdict.status == "FAIL"


async def test_judge_accepts_markdown_fenced_json():
    fenced = "```json\n" + json.dumps({"pass": True, "score": 0.8, "reason": "ok"}) + "\n```"
    client = _transport(lambda request: _chat_response(fenced))
    judge = OpenAICompatibleJudge(base_url="http://llm", api_key="k", client=client)

    verdict = await judge.judge(
        metric="m", rubric="r", copy_text="t", expected={}, product_data={}
    )
    assert verdict.status == "PASS"
    assert verdict.score == Decimal("0.8000")


async def test_judge_requires_api_key():
    judge = OpenAICompatibleJudge(base_url="http://llm", api_key="")
    with pytest.raises(JudgeError, match="LLM_API_KEY"):
        await judge.judge(
            metric="m", rubric="r", copy_text="t", expected={}, product_data={}
        )


async def test_judge_rejects_http_error():
    client = _transport(lambda request: httpx.Response(429, text="rate limited"))
    judge = OpenAICompatibleJudge(base_url="http://llm", api_key="k", client=client)
    with pytest.raises(JudgeError, match="429"):
        await judge.judge(
            metric="m", rubric="r", copy_text="t", expected={}, product_data={}
        )


async def test_judge_retries_invalid_json():
    client = _transport(lambda request: _chat_response("这不是 JSON"))
    judge = OpenAICompatibleJudge(base_url="http://llm", api_key="k", client=client)
    with pytest.raises(JudgeError, match="not usable"):
        await judge.judge(
            metric="m", rubric="r", copy_text="t", expected={}, product_data={}
        )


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


CONTEXT = {
    "copy_text": "家装贷款 利率3.5% 额度300000",
    "expected_facts": {"interest_rate": "3.5%"},
    "channel": "SMS",
}

LLM_SPECS = {
    "persona_match": {"enabled": True, "evaluator": "llm", "rubric": "是否贴合画像"}
}


async def test_llm_metric_records_fail(monkeypatch):
    fake = FakeJudge(
        verdict=JudgeVerdict(status="FAIL", score=Decimal("0.3"), reason="人群不匹配")
    )
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: fake)

    outcomes = await evaluate_specs(LLM_SPECS, CONTEXT)
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.metric_name == "persona_match"
    assert outcome.status == FAIL
    assert outcome.details["evaluator"] == "llm"
    assert outcome.details["reason"] == "人群不匹配"
    assert outcome.details["rubric"] == "是否贴合画像"
    assert fake.calls == 1


async def test_llm_error_is_not_treated_as_pass(monkeypatch):
    fake = FakeJudge(error=JudgeError("LLM_API_KEY is not configured"))
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: fake)

    outcomes = await evaluate_specs(LLM_SPECS, CONTEXT)
    assert outcomes[0].status == ERROR
    assert "LLM_API_KEY" in outcomes[0].details["reason"]


async def test_rule_and_llm_merges_and_skips_when_rule_fails(monkeypatch):
    passing_rule_failing_llm = FakeJudge(
        verdict=JudgeVerdict(status="FAIL", score=Decimal("0.2"), reason="卖点缺失")
    )
    monkeypatch.setattr(
        llm_judge, "get_llm_judge", lambda: passing_rule_failing_llm
    )

    specs = {
        "product_accuracy": {
            "enabled": True,
            "evaluator": "rule_and_llm",
            "checks": ["interest_rate"],
            "rubric": "事实是否一致",
        }
    }
    outcomes = await evaluate_specs(specs, CONTEXT)
    assert len(outcomes) == 1
    assert outcomes[0].status == FAIL
    assert outcomes[0].details["rule"]["missing"] == {}
    assert outcomes[0].details["llm"]["reason"] == "卖点缺失"

    # 规则已失败时不再调用 LLM
    never_called = FakeJudge(
        verdict=JudgeVerdict(status="PASS", score=Decimal("1"), reason="")
    )
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: never_called)

    bad_context = dict(CONTEXT, copy_text="家装贷款 申请便捷")
    outcomes = await evaluate_specs(specs, bad_context)
    assert outcomes[0].status == FAIL
    assert never_called.calls == 0
    assert outcomes[0].details["missing"]
