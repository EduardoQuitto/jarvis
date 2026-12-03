"""Tests for TLS, Keyring, Rate Limiting, Secret Redaction, and Production Hardening."""

import logging
import os
import pytest
from httpx import AsyncClient, ASGITransport

from core.config import Settings, reset_settings
from core.logger import SecretRedactionFilter
from security.keyring import (
    KeyringManager,
    KeyringUnavailableError,
    MemoryKeyringBackend,
    get_secret_backend,
    hash_token,
    verify_token,
)
from security.rate_limiter import RateLimitMiddleware
from security.tls import build_ssl_context, tls_configured
from server.app import create_app


# ---------------------------------------------------------------------------
# TLS
# ---------------------------------------------------------------------------

class TestTLS:
    def test_tls_not_configured_returns_none(self, monkeypatch):
        monkeypatch.delenv("JARVIS_TLS_CERT", raising=False)
        monkeypatch.delenv("JARVIS_TLS_KEY", raising=False)
        assert tls_configured() is False
        assert build_ssl_context() is None

    def test_tls_missing_cert_raises_fail_closed(self, monkeypatch):
        monkeypatch.setenv("JARVIS_TLS_CERT", "/nonexistent/cert.pem")
        monkeypatch.setenv("JARVIS_TLS_KEY", "/nonexistent/key.pem")
        assert tls_configured() is True
        with pytest.raises(FileNotFoundError):
            build_ssl_context()

    def test_production_requires_tls_and_ignores_optional_flag(self, monkeypatch):
        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_TLS_OPTIONAL", "true")
        monkeypatch.delenv("JARVIS_TLS_CERT", raising=False)
        monkeypatch.delenv("JARVIS_TLS_KEY", raising=False)
        with pytest.raises(RuntimeError, match="TLS is required in production"):
            build_ssl_context()

    def test_valid_cert_and_cli_uvicorn_config(self, tmp_path, monkeypatch):
        import shutil
        import ssl
        import subprocess
        import uvicorn
        import core.cli as cli_mod

        openssl = shutil.which("openssl")
        if not openssl:
            pytest.skip("openssl binary not available")

        cert_file = tmp_path / "cert.pem"
        key_file = tmp_path / "key.pem"
        subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key_file), "-out", str(cert_file),
                "-days", "1", "-nodes", "-subj", "/CN=localhost",
            ],
            check=True,
            capture_output=True,
        )

        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_DEBUG", "false")
        monkeypatch.setenv("JARVIS_API_KEY", "strong-prod-key-1234567890abcdef")
        monkeypatch.setenv("JARVIS_TLS_CERT", str(cert_file))
        monkeypatch.setenv("JARVIS_TLS_KEY", str(key_file))
        reset_settings()

        ctx = build_ssl_context()
        assert isinstance(ctx, ssl.SSLContext)
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
        assert ctx.verify_mode == ssl.CERT_NONE

        captured = {}
        monkeypatch.setattr(uvicorn, "run", lambda **kwargs: captured.update(kwargs))
        cli_mod.run_server()

        assert "ssl" not in captured
        assert "ssl_context_factory" in captured
        cfg = uvicorn.Config(
            captured["app"],
            host=captured["host"],
            port=captured["port"],
            factory=captured["factory"],
            ssl_context_factory=captured["ssl_context_factory"],
        )
        assert cfg.is_ssl is True
        cfg.load()
        assert isinstance(cfg.ssl, ssl.SSLContext)
        assert cfg.ssl.minimum_version == ssl.TLSVersion.TLSv1_2

    def test_run_server_dev_mode_no_tls(self, monkeypatch):
        import uvicorn
        import core.cli as cli_mod

        monkeypatch.setenv("JARVIS_ENV", "development")
        monkeypatch.delenv("JARVIS_TLS_CERT", raising=False)
        monkeypatch.delenv("JARVIS_TLS_KEY", raising=False)
        reset_settings()

        captured = {}
        monkeypatch.setattr(uvicorn, "run", lambda **kwargs: captured.update(kwargs))
        cli_mod.run_server()

        assert "ssl" not in captured
        assert "ssl_context_factory" not in captured

    def test_run_server_production_without_tls_fails_closed(self, monkeypatch):
        import uvicorn
        import core.cli as cli_mod

        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_DEBUG", "false")
        monkeypatch.setenv("JARVIS_API_KEY", "strong-prod-key-1234567890abcdef")
        monkeypatch.setenv("JARVIS_TLS_OPTIONAL", "true")
        monkeypatch.delenv("JARVIS_TLS_CERT", raising=False)
        monkeypatch.delenv("JARVIS_TLS_KEY", raising=False)
        reset_settings()

        called = False

        def _should_not_run(**kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(uvicorn, "run", _should_not_run)
        with pytest.raises(RuntimeError, match="TLS is required in production"):
            cli_mod.run_server()
        assert called is False


# ---------------------------------------------------------------------------
# Keyring & Provisioning
# ---------------------------------------------------------------------------

class TestKeyring:
    def test_mock_backend_only_when_enabled(self, monkeypatch):
        monkeypatch.setenv("JARVIS_KEYRING_MOCK", "true")
        backend = get_secret_backend()
        assert isinstance(backend, MemoryKeyringBackend)
        backend.set_secret("dev-1", "super-secret")
        assert backend.get_secret("dev-1") == "super-secret"
        assert backend.delete_secret("dev-1") is True
        assert backend.get_secret("dev-1") is None

    def test_unavailable_backend_fails_closed(self, monkeypatch):
        """Test that keyring fails closed when no secure backend is available.
        
        This test mocks all backends to simulate an environment with no secure
        keyring (e.g., headless Linux without DBUS/Secret Service).
        """
        import builtins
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
        original_import = builtins.__import__
        def _mock_import(name, *args, **kwargs):
            if name == "keyring":
                raise ImportError("keyring not available")
            return original_import(name, *args, **kwargs)
        monkeypatch.setattr(builtins, "__import__", _mock_import)
        
        with pytest.raises(KeyringUnavailableError):
            get_secret_backend()

    def test_provision_rotate_revoke_lifecycle(self):
        mgr = KeyringManager(backend=MemoryKeyringBackend())
        raw1, rec1 = mgr.provision("dev-1", owner_id="alice")
        assert mgr.verify("dev-1", raw1) is True
        assert rec1.token_hash == hash_token(raw1)
        assert rec1.token_hash != raw1

        raw2, rec2 = mgr.rotate("dev-1", owner_id="alice")
        assert mgr.verify("dev-1", raw1) is False
        assert mgr.verify("dev-1", raw2) is True

        revoked_count = mgr.revoke("dev-1")
        assert revoked_count == 1
        assert mgr.verify("dev-1", raw2) is False


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

class TestRateLimiting:
    @pytest.mark.asyncio
    async def test_rate_limiter_blocks_excess_requests(self):
        from fastapi import FastAPI
        app = FastAPI()
        app.add_middleware(RateLimitMiddleware, rpm=2, burst=1)

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # First 3 requests allowed (rpm=2 + burst=1 = capacity 3)
            for _ in range(3):
                r = await client.get("/ping")
                assert r.status_code == 200
            # 4th request must be rate limited
            r4 = await client.get("/ping")
            assert r4.status_code == 429
            assert "Retry-After" in r4.headers


# ---------------------------------------------------------------------------
# Secret redaction in logs
# ---------------------------------------------------------------------------

class TestSecretRedaction:
    def test_canary_secrets_redacted_in_logs(self):
        canary_bearer = "CANARY_BEARER_SECRET_99999"
        canary_api_key = "CANARY_API_KEY_88888"
        canary_dev_tok = "CANARY_DEV_TOK_77777"

        filt = SecretRedactionFilter()
        record = logging.LogRecord(
            name="test",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg=f"Authorization: Bearer {canary_bearer}, api_key={canary_api_key}, X-Device-Token: {canary_dev_tok}",
            args=(),
            exc_info=None,
        )
        filt.filter(record)
        assert canary_bearer not in record.msg
        assert canary_api_key not in record.msg
        assert canary_dev_tok not in record.msg
        assert "[REDACTED]" in record.msg


# ---------------------------------------------------------------------------
# Production Config Hardening
# ---------------------------------------------------------------------------

class TestProductionHardening:
    def test_rejects_default_api_key_in_production(self, monkeypatch):
        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_DEBUG", "false")
        monkeypatch.setenv("JARVIS_API_KEY", "jarvis-dev-insecure-key-change-me")
        with pytest.raises(ValueError, match="JARVIS_API_KEY"):
            Settings()

    def test_rejects_debug_true_in_production(self, monkeypatch):
        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_DEBUG", "true")
        monkeypatch.setenv("JARVIS_API_KEY", "strong-prod-key-1234567890abcdef")
        with pytest.raises(ValueError, match="JARVIS_DEBUG"):
            Settings()

    def test_rejects_wildcard_cors_in_production(self, monkeypatch):
        monkeypatch.setenv("JARVIS_ENV", "production")
        monkeypatch.setenv("JARVIS_DEBUG", "false")
        monkeypatch.setenv("JARVIS_API_KEY", "strong-prod-key-1234567890abcdef")
        monkeypatch.setenv("JARVIS_CORS_ORIGINS", '["*"]')
        with pytest.raises(ValueError, match="CORS"):
            Settings()
