"""Agent 运行适配层：评测系统只依赖这个接口，具体 Agent 实现由外部注入。"""

from dataclasses import dataclass, field
from typing import Protocol

from app.core.config import settings


@dataclass
class AgentRunResult:
    output_data: dict
    trace_id: str | None = None
    token_usage: dict | None = field(default=None)


class AgentRunner(Protocol):
    """一次 Agent 调用的抽象：输入用例数据与产品快照，返回输出与可观测信息。"""

    async def run(
        self,
        *,
        input_data: dict,
        product_data: dict,
        config: dict,
    ) -> AgentRunResult: ...


class StaticAgentRunner:
    """内置假实现，用于本地跑通执行链路；接入真实 Agent 时替换该依赖即可。"""

    def __init__(self, output_data: dict | None = None) -> None:
        self._output_data = output_data or {
            "draft": "【占位输出】尚未接入真实营销文案 Agent"
        }

    async def run(
        self,
        *,
        input_data: dict,
        product_data: dict,
        config: dict,
    ) -> AgentRunResult:
        return AgentRunResult(output_data=dict(self._output_data))


_default_runner = StaticAgentRunner()


def get_agent_runner() -> AgentRunner:
    """FastAPI 依赖，测试中可用 dependency_overrides 替换。

    AGENT_RUNNER=loan_marketing 时调用真实营销文案 Agent 服务。
    """

    if settings.AGENT_RUNNER == "loan_marketing":
        from app.agent.loan_marketing_runner import LoanMarketingAgentRunner

        return LoanMarketingAgentRunner()

    return _default_runner
