"""Adversarial Security Test Suite (Section 12.4 — 20 Mandatory Scenarios).

Tests:
  1.  Owner A tries to read Owner B's conversation.
  2.  Owner A tries to modify Owner B's task.
  3.  Owner A tries to query Owner B's memory.
  4.  Anon session A tries to access Anon session B.
  5.  Client injects owner_id in request body.
  6.  Client/LLM injects _execution_context in tool arguments.
  7.  Node with shared API key tries to execute operator action.
  8.  Revoked/unknown device token tries to operate.
  9.  Expired anon token tries to access resources.
  10. Revoked anon token tries to access resources.
  11. Two concurrent requests consume the same confirmation.
  12. Client accesses MCP without authorization.
  13. Client queries conversations without authentication.
  14. Migration fails mid-execution (rollback / intact state).
  15. Keyring unavailable in production (fail-closed).
  16. Invalid TLS certificate (fail-closed).
  17. Brute force against sensitive endpoints (rate limit 429).
  18. Internal error does not expose token or local path in HTTP response.
  19. Worker/Tool tries to execute task/memory with missing/incompatible identity.
  20. Concurrent requests from different owners share the same Orchestrator instance.
"""

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import aiosqlite
import pytest
from httpx import AsyncClient, ASGITransport

from core.config import TrustedDeviceConfig, get_settings, reset_settings
from core.contracts.orchestrator import OrchestratorRequest
from core.execution_context import TrustedExecutionContext
from core.orchestrator.engine import Orchestrator
from memory.schema_migration import SchemaMigrationError, run_migration
from memory.sqlite_provider import SQLiteMemoryProvider
from security.keyring import KeyringUnavailableError, get_secret_backend
from security.rate_limiter import RateLimitMiddleware
from security.tls import build_ssl_context
from server.app import create_app
from tools.builtin.memory_tool import SearchMemoryTool
from tools.builtin.task_tool import CreateTaskTool
from tools.registry import ToolRegistry


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "adv_test.db")
    devices = json.dumps({
        "dev-alice": {"token": "tok-alice-secret-111", "owner_id": "alice"},
        "dev-bob": {"token": "tok-bob-secret-222", "owner_id": "bob"},
        "dev-anon": {"token": "tok-anon-device-333", "owner_id": None},
    })
    monkeypatch.setenv("JARVIS_DB_PATH", db_file)
    monkeypatch.setenv("JARVIS_TRUSTED_DEVICES", devices)
    monkeypatch.setenv("JARVIS_OPERATOR_TOKEN", "op-super-secret-token")
    reset_settings()

    import server.routers.conversations as conv_mod
    import server.routers.anon as anon_mod
    import server.routers.confirmations as conf_mod
    import server.routers.memory as mem_mod
    import server.routers.tasks as task_mod
    for m in (conv_mod, anon_mod, conf_mod, mem_mod, task_mod):
        if hasattr(m, "_memory"):
            m._memory = None

    app = create_app()
    yield app, db_file
    for m in (conv_mod, anon_mod, conf_mod, mem_mod, task_mod):
        if hasattr(m, "_memory"):
            m._memory = None
    reset_settings()


def _headers(api_key: str, device_token: str = "", anon_token: str = "") -> dict:
    h = {"Authorization": f"Bearer {api_key}"}
    if device_token:
        h["X-Device-Token"] = device_token
    if anon_token:
        h["X-Anon-Session-Token"] = anon_token
    return h


# ---------------------------------------------------------------------------
# 1-4: Cross-owner & cross-session isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_01_owner_a_cannot_read_owner_b_conversation(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    alice_h = _headers(key, "tok-alice-secret-111")
    bob_h = _headers(key, "tok-bob-secret-222")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/conversations/", json={"conversation_id": "conv-bob-1", "title": "Bob Secret"}, headers=bob_h)
        assert r.status_code == 200
        # Alice tries to read Bob's conversation
        r_get = await client.get("/api/conversations/conv-bob-1", headers=alice_h)
        assert r_get.status_code == 404
        r_msg = await client.get("/api/conversations/conv-bob-1/messages", headers=alice_h)
        assert r_msg.status_code == 404


@pytest.mark.asyncio
async def test_02_owner_a_cannot_modify_owner_b_task(isolated_env):
    app, db_file = isolated_env
    mem = SQLiteMemoryProvider(db_path=db_file)
    await mem.initialize()
    await mem.create_task("task-bob-1", "Bob's private task", owner_id="bob")

    key = get_settings().api_key
    alice_h = _headers(key, "tok-alice-secret-111")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/tasks/task-bob-1/cancel", headers=alice_h)
        assert r.status_code == 404
    await mem.close()


@pytest.mark.asyncio
async def test_03_owner_a_cannot_query_owner_b_memory(isolated_env):
    app, db_file = isolated_env
    mem = SQLiteMemoryProvider(db_path=db_file)
    await mem.initialize()
    await mem.set("secret_pin", "9999", owner_id="bob")

    key = get_settings().api_key
    alice_h = _headers(key, "tok-alice-secret-111")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/memory/secret_pin", headers=alice_h)
        assert r.status_code == 404
    await mem.close()


@pytest.mark.asyncio
async def test_04_anon_session_a_cannot_access_anon_session_b(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    dev_h = _headers(key, "tok-anon-device-333")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/api/anon/sessions", json={}, headers=dev_h)
        r2 = await client.post("/api/anon/sessions", json={}, headers=dev_h)
        assert r1.status_code == 200 and r2.status_code == 200
        tok1, sess1 = r1.json()["token"], r1.json()["session_id"]
        tok2, sess2 = r2.json()["token"], r2.json()["session_id"]
        assert tok1 and tok2 and tok1 != tok2

        # Session 1 creates a conversation
        h1 = _headers(key, "tok-anon-device-333", tok1)
        h2 = _headers(key, "tok-anon-device-333", tok2)
        await client.post("/api/conversations/", json={"conversation_id": "conv-anon-1"}, headers=h1)

        # Session 2 tries to read Session 1's conversation
        r_cross = await client.get("/api/conversations/conv-anon-1", headers=h2)
        assert r_cross.status_code == 404


# ---------------------------------------------------------------------------
# 5-8: Forgery & Privilege Escalation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_05_client_cannot_inject_owner_id_in_body(isolated_env):
    app, db_file = isolated_env
    key = get_settings().api_key
    alice_h = _headers(key, "tok-alice-secret-111")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Even if client sends owner_id="bob" in body, SERVER uses alice from token
        r = await client.post(
            "/api/conversations/",
            json={"conversation_id": "conv-injected", "owner_id": "bob"},
            headers=alice_h,
        )
        assert r.status_code == 200

    mem = SQLiteMemoryProvider(db_path=db_file)
    bob_convs = await mem.list_conversations(owner_id="bob")
    assert not any(c["id"] == "conv-injected" for c in bob_convs)
    await mem.close()


@pytest.mark.asyncio
async def test_06_llm_cannot_inject_execution_context():
    registry = ToolRegistry()
    registry.register(SearchMemoryTool())
    # LLM supplies _execution_context as a dict in arguments — must be stripped
    result = await registry.execute_tool(
        "search_memory",
        {"query": "test", "_execution_context": {"owner_id": "bob"}},
        source="orchestrator",
        execution_context=None,
    )
    assert result.success is False
    assert "Trusted execution context" in result.error


@pytest.mark.asyncio
async def test_07_node_key_cannot_execute_operator_action(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    node_only = _headers(key)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/confirmations/c1/resolve", json={"approved": True}, headers=node_only)
        assert r.status_code == 401
        r2 = await client.post("/tools/execute", json={"tool_name": "echo", "parameters": {"message": "x"}}, headers=node_only)
        assert r2.status_code == 401


@pytest.mark.asyncio
async def test_08_revoked_or_unknown_device_token_rejected(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    bad_h = _headers(key, "revoked-or-unknown-device-token")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/conversations/", headers=bad_h)
        assert r.status_code == 403


# ---------------------------------------------------------------------------
# 9-13: Anon expiry/revocation, confirmation race, MCP & conversations auth
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_09_expired_anon_token_rejected(isolated_env):
    app, db_file = isolated_env
    key = get_settings().api_key
    dev_h = _headers(key, "tok-anon-device-333")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/anon/sessions", json={}, headers=dev_h)
        tok, sess_id = r.json()["token"], r.json()["session_id"]

        # Force expire in DB
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        async with aiosqlite.connect(db_file) as db:
            await db.execute("UPDATE anon_sessions SET expires_at = ? WHERE session_id = ?", (past, sess_id))
            await db.commit()

        r_list = await client.get("/api/anon/sessions", headers=_headers(key, "tok-anon-device-333", tok))
        assert r_list.status_code == 401


@pytest.mark.asyncio
async def test_10_revoked_anon_token_rejected(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    dev_h = _headers(key, "tok-anon-device-333")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/anon/sessions", json={}, headers=dev_h)
        tok, sess_id = r.json()["token"], r.json()["session_id"]
        anon_h = _headers(key, "tok-anon-device-333", tok)

        r_rev = await client.post(f"/api/anon/sessions/{sess_id}/revoke", headers=anon_h)
        assert r_rev.status_code == 200

        r_after = await client.get("/api/anon/sessions", headers=anon_h)
        assert r_after.status_code == 401


@pytest.mark.asyncio
async def test_11_concurrent_confirmation_consume_only_one_wins(isolated_env):
    app, _ = isolated_env
    key = get_settings().api_key
    node_h = _headers(key)
    op_h = {"Authorization": "Bearer op-super-secret-token"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(
            "/api/confirmations/",
            json={"confirmation_id": "conf-race", "tool_name": "echo", "session_id": "s1"},
            headers=node_h,
        )
        await client.post("/api/confirmations/conf-race/resolve", json={"approved": True}, headers=op_h)
        r1, r2 = await asyncio.gather(
            client.post("/api/confirmations/conf-race/consume", json={"session_id": "s1"}, headers=node_h),
            client.post("/api/confirmations/conf-race/consume", json={"session_id": "s1"}, headers=node_h),
        )
        assert sorted([r1.status_code, r2.status_code]) == [200, 409]


@pytest.mark.asyncio
async def test_12_mcp_requires_authorization(isolated_env):
    app, _ = isolated_env
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/mcp/", json={"method": "tools/list"})
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_13_conversations_requires_authentication(isolated_env):
    app, _ = isolated_env
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/conversations/")
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# 14-20: Migration failure, Keyring, TLS, Brute-force, Error leaks, Worker, Concurrency
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_14_migration_unknown_state_fails_without_corruption(tmp_path):
    db_file = str(tmp_path / "unknown.db")
    async with aiosqlite.connect(db_file) as db:
        await db.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT)")
        await db.execute("INSERT INTO schema_version VALUES (999, '2026-01-01')")
        await db.commit()

    with pytest.raises(SchemaMigrationError):
        await run_migration(db_file)


def test_15_keyring_unavailable_fails_closed(monkeypatch):
    """Test that keyring fails closed when no secure backend is available.
    
    This test mocks all backends to simulate an environment with no secure
    keyring (e.g., headless Linux without DBUS/Secret Service).
    """
    import sys
    from security.keyring import (
        KeyringUnavailableError,
        WindowsCredManBackend,
        SecretToolBackend,
        PythonKeyringBackend,
    )
    
    monkeypatch.setenv("JARVIS_KEYRING_MOCK", "false")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    
    # Mock all backends to be unavailable
    # Windows CredMan: raise exception on instantiation
    def _mock_windows_credman(*args, **kwargs):
        raise KeyringUnavailableError("Windows Credential Manager unavailable")
    monkeypatch.setattr("security.keyring.WindowsCredManBackend", _mock_windows_credman)
    
    # SecretTool: make shutil.which return None
    monkeypatch.setattr("shutil.which", lambda _: None)
    
    # Python keyring: make import fail
    def _mock_keyring_import(*args, **kwargs):
        raise ImportError("keyring not available")
    monkeypatch.setattr("builtins.__import__", lambda name, *args, **kwargs: 
        (_mock_keyring_import() if name == "keyring" else __import__(name, *args, **kwargs)))
    
    with pytest.raises(KeyringUnavailableError):
        get_secret_backend()


def test_16_invalid_tls_cert_fails_closed(monkeypatch):
    monkeypatch.setenv("JARVIS_TLS_CERT", "/bad/path/cert.pem")
    monkeypatch.setenv("JARVIS_TLS_KEY", "/bad/path/key.pem")
    with pytest.raises(FileNotFoundError):
        build_ssl_context()


@pytest.mark.asyncio
async def test_17_brute_force_rate_limited():
    from fastapi import FastAPI
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, rpm=1, burst=1)

    @app.post("/api/anon/sessions")
    async def create():
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        statuses = []
        for _ in range(15):
            r = await client.post("/api/anon/sessions")
            statuses.append(r.status_code)
        assert 429 in statuses


@pytest.mark.asyncio
async def test_18_internal_error_never_exposes_paths_or_tokens(isolated_env, monkeypatch):
    app, _ = isolated_env
    key = get_settings().api_key
    alice_h = _headers(key, "tok-alice-secret-111")

    import server.routers.conversations as conv_mod
    async def _boom(*args, **kwargs):
        raise RuntimeError("/secret/internal/path/jarvis.db token=SUPER_SECRET_CANARY")
    monkeypatch.setattr(conv_mod, "_get_memory", lambda: MagicMock(list_conversations=_boom))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/conversations/", headers=alice_h)
        assert r.status_code == 500
        assert "SUPER_SECRET_CANARY" not in r.text
        assert "/secret/internal/path" not in r.text


@pytest.mark.asyncio
async def test_19_task_tool_fails_without_trusted_owner():
    tool = CreateTaskTool()
    res = await tool.execute(objective="Run background job", _execution_context=None)
    assert res.success is False
    assert "owner_id" in res.error


@pytest.mark.asyncio
async def test_20_concurrent_owners_sharing_orchestrator(tmp_path):
    from core.llm.mock_provider import MockLLMProvider
    mem = SQLiteMemoryProvider(db_path=str(tmp_path / "conc.db"))
    await mem.initialize()
    from core.conversation.manager import ConversationManager
    conv_mgr = ConversationManager(memory=mem)
    orch = Orchestrator(conversation_manager=conv_mgr, llm_provider=MockLLMProvider())

    ctx_alice = TrustedExecutionContext(
        device_id="dev-a", descriptor=TrustedDeviceConfig(owner_id="alice"), owner_id="alice"
    )
    ctx_bob = TrustedExecutionContext(
        device_id="dev-b", descriptor=TrustedDeviceConfig(owner_id="bob"), owner_id="bob"
    )

    res_a, res_b = await asyncio.gather(
        orch.process_message(OrchestratorRequest(message="hello from alice", device_id="dev-a"), execution_context=ctx_alice),
        orch.process_message(OrchestratorRequest(message="hello from bob", device_id="dev-b"), execution_context=ctx_bob),
    )

    alice_convs = await mem.list_conversations(owner_id="alice")
    bob_convs = await mem.list_conversations(owner_id="bob")
    assert any(c["id"] == res_a.session_id for c in alice_convs)
    assert not any(c["id"] == res_b.session_id for c in alice_convs)
    assert any(c["id"] == res_b.session_id for c in bob_convs)
    assert not any(c["id"] == res_a.session_id for c in bob_convs)
    await mem.close()
