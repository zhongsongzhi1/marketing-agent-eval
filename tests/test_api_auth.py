import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


async def test_requests_require_api_key_when_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "secret-key")

    denied = await client.get("/tasks")
    assert denied.status_code == 401

    wrong = await client.get("/tasks", headers={"x-api-key": "bad"})
    assert wrong.status_code == 401

    allowed = await client.get("/tasks", headers={"x-api-key": "secret-key"})
    assert allowed.status_code == 200


async def test_health_endpoints_stay_public(client, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "secret-key")

    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/health/db")).status_code == 200


async def test_open_when_api_key_not_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", None)

    assert (await client.get("/tasks")).status_code == 200
