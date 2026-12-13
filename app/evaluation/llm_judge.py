"""LLM Judge：用 OpenAI 兼容接口对难以规则化的指标做判定。

只依赖标准 chat/completions + JSON 输出，不绑定具体厂商；
未配置 API Key 时显式抛错，由评测器记录为 ERROR，绝不伪装成 PASS。
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

import httpx

from app.core.config import settings

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"

SYSTEM_PROMPT = (
    "你是贷款营销文案的质检员。请依据给定评分标准判断待测文案是否达标，"
    "只输出 JSON：{\"pass\": true/false, \"score\": 0~1, \"reason\": \"简短理由\"}。"
    "不要输出任何额外文字。"
)


class JudgeError(RuntimeError):
    """LLM 调用或响应解析失败。"""


@dataclass
class JudgeVerdict:
    status: str
    score: Decimal | None
    reason: str
    raw: dict = field(default_factory=dict)


class LLMJudge(Protocol):
    async def judge(
        self,
        *,
        metric: str,
        rubric: str,
        copy_text: str,
        expected: dict,
        product_data: dict,
    ) -> JudgeVerdict: ...


class OpenAICompatibleJudge:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = (base_url or settings.LLM_API_BASE_URL).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.LLM_API_KEY
        self._model = model or settings.LLM_MODEL
        self._timeout = timeout or settings.LLM_TIMEOUT_SECONDS
        self._client = client

    async def judge(
        self,
        *,
        metric: str,
        rubric: str,
        copy_text: str,
        expected: dict,
        product_data: dict,
    ) -> JudgeVerdict:
        if not self._api_key:
            raise JudgeError("LLM_API_KEY is not configured")

        payload = {
            "model": self._model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": self._build_user_prompt(
                    metric=metric,
                    rubric=rubric,
                    copy_text=copy_text,
                    expected=expected,
                    product_data=product_data,
                )},
            ],
        }

        last_error: str | None = None
        for _ in range(2):
            content = await self._request(payload)
            try:
                return self._parse(content)
            except (ValueError, KeyError, TypeError) as exc:
                last_error = str(exc)
        raise JudgeError(f"llm response is not usable: {last_error}")

    async def _request(self, payload: dict) -> str:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            if self._client is not None:
                response = await self._client.post(
                    f"{self._base_url}/chat/completions", json=payload, headers=headers
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(
                        f"{self._base_url}/chat/completions", json=payload, headers=headers
                    )
        except httpx.HTTPError as exc:
            raise JudgeError(f"llm request failed: {exc}") from exc

        if response.status_code >= 400:
            raise JudgeError(
                f"llm http {response.status_code}: {response.text[:200]}"
            )
        body = response.json()
        return body["choices"][0]["message"]["content"]

    @staticmethod
    def _build_user_prompt(
        *,
        metric: str,
        rubric: str,
        copy_text: str,
        expected: dict,
        product_data: dict,
    ) -> str:
        return (
            f"指标：{metric}\n"
            f"评分标准：{rubric}\n"
            f"预期事实：{json.dumps(expected, ensure_ascii=False)}\n"
            f"产品数据：{json.dumps(product_data, ensure_ascii=False)}\n"
            f"待测文案：{copy_text}"
        )

    @staticmethod
    def _parse(content: str) -> JudgeVerdict:
        text = content.strip()
        # 部分模型会把 JSON 包在 ```json ... ``` 里
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
            if text.endswith("```"):
                text = text[: -len("```")]
            text = text.strip()
        data = json.loads(text)
        passed = data.get("pass")
        if passed is None and "score" in data:
            passed = float(data["score"]) >= 0.6
        if passed is None:
            raise ValueError("missing pass/score field")

        score = data.get("score")
        score_value: Decimal | None = None
        if score is not None:
            score_value = Decimal(str(score)).quantize(Decimal("0.0001"))
            score_value = min(max(score_value, Decimal("0")), Decimal("1"))

        return JudgeVerdict(
            status=STATUS_PASS if passed else STATUS_FAIL,
            score=score_value,
            reason=str(data.get("reason") or ""),
            raw=data,
        )


_default_judge: LLMJudge | None = None


def get_llm_judge() -> LLMJudge:
    global _default_judge
    if _default_judge is None:
        _default_judge = OpenAICompatibleJudge()
    return _default_judge
