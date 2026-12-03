"""Tests for central confirmation lifecycle, operator-only resolve, and atomic single-use."""

import asyncio
import pytest
from httpx import AsyncClient, ASGITransport

from core.config import get_settings, reset_settings
from server.app import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    db_file = str(tmp_path / "confirmations_test.db")
    monkeypatch.setenv("JARVIS_DB_PATH", db_file)
    monkeypatch.setenv("JARVIS_OPERATOR_TOKEN", "op-secret-token-123")
    reset_settings()
    import server.routers.confirmations as conf_mod
    conf_mod._memory = None
    yield create_app()
    conf_mod._memory = None
    reset_settings()


@pytest.mark.asyncio
async def test_confirmation_create_resolve_atomic_consume(app):
    settings = get_settings()
    node_headers = {"Authorization": f"Bearer {settings.api_key}"}
    op_headers = {"Authorization": "Bearer op-secret-token-123"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Create confirmation
        r_create = await client.post(
            "/api/confirmations/",
            json={
                "confirmation_id": "conf-100",
                "tool_name": "launch_application",
                "arguments": {"app_name": "notepad"},
                "session_id": "sess-1",
            },
            headers=node_headers,
        )
        assert r_create.status_code == 200

        # 2. Node key CANNOT resolve
        r_node_resolve = await client.post(
            "/api/confirmations/conf-100/resolve",
            json={"approved": True},
            headers=node_headers,
        )
        assert r_node_resolve.status_code == 401

        # 3. Operator CAN resolve
        r_op_resolve = await client.post(
            "/api/confirmations/conf-100/resolve",
            json={"approved": True},
            headers=op_headers,
        )
        assert r_op_resolve.status_code == 200

        # 4. Concurrent consume — exactly ONE wins
        r_a, r_b = await asyncio.gather(
            client.post(
                "/api/confirmations/conf-100/consume",
                json={"session_id": "sess-1"},
                headers=node_headers,
            ),
            client.post(
                "/api/confirmations/conf-100/consume",
                json={"session_id": "sess-1"},
                headers=node_headers,
            ),
        )
        statuses = sorted([r_a.status_code, r_b.status_code])
        assert statuses == [200, 409]
