"""线上质量告警：阈值判断与 Webhook 推送。

Webhook 使用飞书自定义机器人文本消息格式，同时兼容只关心 status_code 的通用接收端。
"""

import httpx


class AlertError(RuntimeError):
    """告警推送失败：网络错误或接收端返回 4xx/5xx。"""


def should_alert(
    summary: dict, *, threshold: float, min_results: int
) -> bool:
    """样本量达标且失败率达到阈值才告警，避免低样本误报。"""

    if int(summary.get("results_total") or 0) < min_results:
        return False
    pass_rate = summary.get("pass_rate")
    if pass_rate is None:
        return False
    fail_rate = 1 - float(pass_rate)
    return fail_rate >= threshold


def build_payload(summary: dict, *, threshold: float) -> dict:
    pass_rate = summary.get("pass_rate")
    rate_text = "-" if pass_rate is None else f"{float(pass_rate) * 100:.1f}%"
    lines = [
        "【线上质量告警】营销文案 Agent 通过率低于阈值",
        f"通过率：{rate_text}（阈值 {threshold * 100:.0f}%）",
        f"评测运行：{summary.get('runs_evaluated', 0)}，失败运行：{summary.get('runs_failed', 0)}",
        f"结果数：{summary.get('results_total', 0)}"
        f"（通过 {summary.get('passed', 0)} / 失败 {summary.get('failed', 0)}"
        f" / 错误 {summary.get('error', 0)}）",
    ]
    failing_metrics = [
        f"{item['metric_name']} {item['passed']}/{item['total']}"
        for item in summary.get("metrics", [])
        if item.get("failed")
    ]
    if failing_metrics:
        lines.append("失败指标：" + "、".join(failing_metrics))
    if summary.get("since"):
        lines.append(f"统计窗口：{summary['since']} ~ {summary.get('until') or '至今'}")
    return {"msg_type": "text", "content": {"text": "\n".join(lines)}}


async def send_alert(
    url: str,
    payload: dict,
    *,
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> dict:
    try:
        if client is not None:
            response = await client.post(url, json=payload)
        else:
            async with httpx.AsyncClient(timeout=timeout) as http_client:
                response = await http_client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise AlertError(f"alert webhook failed: {exc}") from exc

    if response.status_code >= 400:
        raise AlertError(
            f"alert webhook http {response.status_code}: {response.text[:200]}"
        )
    return {"status_code": response.status_code}
