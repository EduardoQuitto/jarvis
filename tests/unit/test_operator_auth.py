"""Tests for operator authentication separation (require_operator_auth vs require_node_auth)."""

import pytest
from httpx import AsyncClient, ASGITransport

from core.config import get_settings, reset_settings
from server.app import create_app


@pytest.fixture
def app():
    return create_app()


@pytest.mark.asyncio
async def test_operator_auth_fails_closed_when_unset(app, monkeypatch):
    monkeypatch.delenv("JARVIS_OPERATOR_TOKEN", raising=False)
    reset_settings()
    settings = get_settings()
    node_headers = {"Authorization": f"Bearer {settings.api_key}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Node key must NOT grant operator access to /tools/execute
        r = await client.post(
            "/tools/execute",
            json={"tool_name": "echo", "parameters": {"message": "hi"}, "confirmed": False},
            headers=node_headers,
        )
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_node_key_cannot_resolve_confirmations(app, monkeypatch):
    monkeypatch.setenv("JARVIS_OPERATOR_TOKEN", "real-operator-token-xyz")
    reset_settings()
    settings = get_settings()
    node_headers = {"Authorization": f"Bearer {settings.api_key}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/confirmations/confirm-fake/resolve",
            json={"approved": True},
            headers=node_headers,
        )
        assert r.status_code == 401

        r2 = await client.post(
            "/api/chat/confirm",
            json={"confirmation_id": "confirm-fake", "approved": True},
            headers=node_headers,
        )
        assert r2.status_code == 401
    reset_settings()
