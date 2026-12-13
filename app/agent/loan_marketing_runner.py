"""接入真实 loan_marketing_agent 的 HTTP 适配器。

外部服务只暴露 `POST /api/v1/generate`，本适配器把评测用例的 input_data 映射成
该接口的请求体，再把返回的 variants 收敛成评测系统可直接判定的 draft 文案。
"""

import httpx

from app.agent.runner import AgentRunResult
from app.core.config import settings


class AgentExecutionError(RuntimeError):
    """Agent 调用失败：网络错误、HTTP 错误或返回结构不可用。"""


class LoanMarketingAgentRunner:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        generate_path: str | None = None,
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = (base_url or settings.AGENT_BASE_URL).rstrip("/")
        self._generate_path = generate_path or settings.AGENT_GENERATE_PATH
        self._timeout = timeout or settings.AGENT_TIMEOUT_SECONDS
        self._client = client

    async def run(
        self,
        *,
        input_data: dict,
        product_data: dict,
        config: dict,
    ) -> AgentRunResult:
        payload = self._build_payload(input_data, product_data, config)
        data = await self._generate(payload)
        return self._to_result(data, config)

    # ------------------------------------------------------------ 请求映射

    @staticmethod
    def _build_payload(input_data: dict, product_data: dict, config: dict) -> dict:
        source = dict(input_data or {})
        product = dict(product_data or {})
        config = dict(config or {})

        product_code = source.get("product_code") or product.get("product_code")
        if not product_code:
            raise AgentExecutionError(
                "input_data.product_code is required to call loan marketing agent"
            )

        selling_points = source.get("selling_points")
        if not selling_points:
            fallback = product.get("selling_points") or product.get("highlights") or []
            selling_points = list(fallback) if isinstance(fallback, (list, tuple)) else []

        return {
            "product_code": product_code,
            "target_persona": source.get("target_persona")
            or product.get("target_persona")
            or "有资金需求的客户",
            "scenario": source.get("scenario") or "日常营销触达",
            "selling_points": selling_points,
            "channel": source.get("channel") or config.get("channel") or "WeChat",
            "tone_score": int(source.get("tone_score", 50)),
            "extra_context": source.get("extra_context") or "",
            "session_id": source.get("session_id") or config.get("session_id"),
            "user_id": source.get("user_id") or "evaluation-agent",
        }

    # ------------------------------------------------------------ HTTP 调用

    async def _generate(self, payload: dict) -> dict:
        url = f"{self._base_url}{self._generate_path}"
        try:
            if self._client is not None:
                response = await self._client.post(url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise AgentExecutionError(f"agent request failed: {exc}") from exc

        if response.status_code >= 400:
            raise AgentExecutionError(
                f"agent http {response.status_code}: {response.text[:200]}"
            )
        return response.json()

    # ------------------------------------------------------------ 响应映射

    @staticmethod
    def _to_result(data: dict, config: dict) -> AgentRunResult:
        variants = data.get("variants") or []
        if not isinstance(variants, list) or not variants:
            raise AgentExecutionError("agent returned no variants")

        index = int((config or {}).get("variant_index", 0) or 0)
        chosen = variants[index] if 0 <= index < len(variants) else variants[0]

        return AgentRunResult(
            output_data={
                "draft": str(chosen.get("content") or ""),
                "style": chosen.get("style"),
                "is_compliant": chosen.get("is_compliant"),
                "highlight_fields": chosen.get("highlight_fields") or [],
                "variants": variants,
            },
            trace_id=data.get("workflow_id"),
        )
