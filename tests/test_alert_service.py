import httpx
import pytest

from app.services import alert_service


def _summary(*, passed: int = 1, failed: int = 9, error: int = 0) -> dict:
    total = passed + failed + error
    pass_rate = round(passed / total, 4) if total else None
    return {
        "since": "2026-12-13T00:00:00+00:00",
        "until": None,
        "runs_evaluated": 5,
        "runs_failed": 4,
        "results_total": total,
        "passed": passed,
        "failed": failed,
        "error": error,
        "pass_rate": pass_rate,
        "metrics": [
            {
                "metric_name": "marketing_compliance",
                "passed": passed,
                "failed": failed,
                "error": error,
                "total": total,
                "pass_rate": pass_rate,
            }
        ],
    }


def test_should_alert_requires_enough_samples():
    summary = _summary(passed=0, failed=1)
    assert alert_service.should_alert(summary, threshold=0.2, min_results=10) is False


def test_should_alert_when_fail_rate_reaches_threshold():
    blocking = _summary(passed=3, failed=7)
    assert alert_service.should_alert(blocking, threshold=0.5, min_results=10) is True

    healthy = _summary(passed=9, failed=1)
    assert alert_service.should_alert(healthy, threshold=0.2, min_results=10) is False


def test_should_alert_ignores_empty_summary():
    empty = {"results_total": 0, "pass_rate": None}
    assert alert_service.should_alert(empty, threshold=0.0, min_results=0) is False


def test_build_payload_contains_fail_rate_and_metric():
    payload = alert_service.build_payload(_summary(passed=2, failed=8), threshold=0.2)
    text = payload["content"]["text"]
    assert payload["msg_type"] == "text"
    assert "线上质量告警" in text
    assert "20.0%（阈值 20%）" in text
    assert "marketing_compliance 2/10" in text


async def test_send_alert_posts_json():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://hook"
    )
    result = await alert_service.send_alert(
        "http://hook", {"msg_type": "text"}, client=client
    )
    assert result["status_code"] == 200
    assert b"msg_type" in captured["body"]


async def test_send_alert_raises_on_http_error():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text="boom")),
        base_url="http://hook",
    )
    with pytest.raises(alert_service.AlertError, match="500"):
        await alert_service.send_alert("http://hook", {}, client=client)
