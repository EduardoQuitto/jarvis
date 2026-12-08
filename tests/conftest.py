"""Shared test fixtures and cleanup for JARVIS test suite."""

import gc
import os
import time
import warnings

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.config import reset_settings


def _build_test_license_fixture() -> tuple[str, str]:
    """Generate an ephemeral Ed25519 test keypair and valid license JWT."""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    now = int(time.time())
    token = jwt.encode(
        {
            "customer_id": "test-suite-customer",
            "installation_id": "test-suite-install",
            "max_devices": 100,
            "tier": "enterprise",
            "issued_at": now - 60,
            "expires_at": now + 86400,
        },
        priv_pem,
        algorithm="EdDSA",
    )
    return pub_pem, token


_TEST_LICENSE_PUBLIC_PEM, _TEST_LICENSE_TOKEN = _build_test_license_fixture()


@pytest.fixture(autouse=True)
def _isolate_test_environment(tmp_path, monkeypatch):
    """Isolate every test in a clean environment.

    - DB path is a per-test temp file (never touches data/jarvis.db).
    - Node identity and remote-bridge settings are pinned to canonical
      test defaults, so tests never depend on the developer's real .env.
    - All global singletons are reset between tests.
    - gc.collect() is forced so aiosqlite's non-daemon worker thread
      closes via __del__ instead of hanging pytest at exit.
    """
    # 1. Isolate DB
    test_db = str(tmp_path / "test.db")
    monkeypatch.setenv("JARVIS_DB_PATH", test_db)
    # 1b. Pin node identity to code defaults (real .env may define jarvis-core/CORE)
    monkeypatch.setenv("JARVIS_NODE_ID", "node2-dev")
    monkeypatch.setenv("JARVIS_NODE_ROLE", "NODE2")
    monkeypatch.setenv("JARVIS_ENV", "development")
    # 1c. Disable the CORE -> SERVER bridge by default (tests that need it
    # opt in explicitly via monkeypatch.setenv("JARVIS_SERVER_URL", ...))
    monkeypatch.setenv("JARVIS_SERVER_URL", "")
    monkeypatch.setenv("JARVIS_SERVER_API_KEY", "")
    # 1d. Disable the Google cloud slot by default (the developer's real .env
    # may contain a key; tests that need it opt in explicitly). This keeps
    # the suite hermetic: no real network, no real credentials.
    monkeypatch.setenv("JARVIS_GOOGLE_API_KEY", "")
    # 1e. Provide a valid ephemeral test license so existing tests run normally
    # while production remains fail-closed. License-specific tests override these.
    monkeypatch.setattr("security.license_manager.EMBEDDED_PUBLIC_KEY_PEM", _TEST_LICENSE_PUBLIC_PEM)
    monkeypatch.setenv("JARVIS_LICENSE_KEY", _TEST_LICENSE_TOKEN)
    monkeypatch.setenv("JARVIS_LICENSE_FILE", str(tmp_path / "missing-license.key"))
    monkeypatch.setenv("JARVIS_LICENSE_GRACE_DAYS", "7")
    monkeypatch.setenv("JARVIS_LICENSE_SERVER_URL", "")
    reset_settings()

    # 2. Reset tool registry
    from tools.registry import get_tool_registry, ToolRegistry
    import tools.registry as _tr_mod
    _tr_mod._registry = None

    # 3. Reset provider registry
    from core.llm.registry import get_provider_registry, ProviderRegistry
    import core.llm.registry as _pr_mod
    _pr_mod._provider_registry = None

    # 4. Reset event bus
    from core.events.bus import get_event_bus
    import core.events.bus as _eb_mod
    _eb_mod._event_bus = None

    # 5. Reset confirmation manager
    from core.orchestrator.confirmation import get_confirmation_manager
    import core.orchestrator.confirmation as _cm_mod
    _cm_mod._confirmation_manager = None

    # 6. Reset chat module orchestrator (avoids retaining globals across tests)
    try:
        import server.routers.chat as _chat_mod
        _chat_mod._orchestrator = None
    except (ImportError, AttributeError):
        pass

    # 7. Reset tasks/devices routers globals
    try:
        import server.routers.tasks as _tasks_mod
        _tasks_mod._task_manager = None
    except (ImportError, AttributeError):
        pass
    try:
        import server.routers.devices as _devices_mod
        _devices_mod._registry = None
    except (ImportError, AttributeError):
        pass
    try:
        import server.routers.memory as _mem_mod
        _mem_mod._memory = None
    except (ImportError, AttributeError):
        pass
    try:
        import server.routers.conversations as _conv_mod
        _conv_mod._memory = None
    except (ImportError, AttributeError):
        pass
    try:
        import server.routers.confirmations as _conf_mod
        _conf_mod._memory = None
    except (ImportError, AttributeError):
        pass
    try:
        import server.compute as _compute_mod
        _compute_mod.reset_compute_registry()
    except (ImportError, AttributeError):
        pass

    yield

    # 8. Force GC to trigger aiosqlite __del__ on any lingering connections
    gc.collect()


@pytest.fixture(autouse=True)
def _suppress_aiosqlite_thread_warnings():
    """Suppress aiosqlite background thread warnings during test teardown."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        yield
