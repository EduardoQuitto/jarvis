"""Unit tests for commercial JWT license validation and FastAPI gateway enforcement."""

from __future__ import annotations

import time
import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient

from core.config import reset_settings
from scripts.generate_license import generate_keypair, issue_license, main as cli_main
from security.license_manager import (
    LicenseManager,
    LicenseStatus,
    LicenseTier,
    validate_current_license,
)
from server.app import create_app, lifespan


@pytest.fixture
def ed25519_keys():
    return generate_keypair(algorithm="EdDSA")


@pytest.fixture
def rsa_keys():
    return generate_keypair(algorithm="RS256")


class TestLicenseManagerValidation:
    def test_valid_ed25519_license_standard_and_enterprise(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        now = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="acme-corp",
            installation_id="inst-001",
            max_devices=10,
            tier="enterprise",
            valid_days=30,
            algorithm="EdDSA",
            issued_at=now - 3600,
        )
        manager = LicenseManager(public_key_pem=pub_pem)
        result = manager.validate_token(token, source="env", now=now)

        assert result.valid is True
        assert result.status == LicenseStatus.VALID
        assert result.in_grace_period is False
        assert result.source == "env"
        assert result.claims is not None
        assert result.claims.customer_id == "acme-corp"
        assert result.claims.installation_id == "inst-001"
        assert result.claims.max_devices == 10
        assert result.claims.tier == LicenseTier.ENTERPRISE
        assert result.check_device_limit(10) is True
        assert result.check_device_limit(11) is False

    def test_valid_rs256_license(self, rsa_keys):
        priv_pem, pub_pem = rsa_keys
        now = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="integrator-br",
            installation_id="srv-42",
            max_devices=3,
            tier="standard",
            valid_days=90,
            algorithm="RS256",
            issued_at=now - 60,
        )
        manager = LicenseManager(public_key_pem=pub_pem)
        result = manager.validate_token(token, now=now)

        assert result.valid is True
        assert result.status == LicenseStatus.VALID
        assert result.claims is not None
        assert result.claims.tier == LicenseTier.STANDARD
        assert result.claims.max_devices == 3

    def test_license_loaded_from_file(self, tmp_path, ed25519_keys, monkeypatch):
        priv_pem, pub_pem = ed25519_keys
        now = time.time()
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="file-client",
            installation_id="node-a",
            max_devices=5,
            tier="standard",
            valid_days=30,
            issued_at=now - 60,
        )
        key_file = tmp_path / "license.key"
        key_file.write_text(token + "\n", encoding="utf-8")

        monkeypatch.setattr("security.license_manager.EMBEDDED_PUBLIC_KEY_PEM", pub_pem)
        monkeypatch.setenv("JARVIS_LICENSE_KEY", "")
        monkeypatch.setenv("JARVIS_LICENSE_FILE", str(key_file))
        reset_settings()

        result = validate_current_license(now=now)
        assert result.valid is True
        assert result.status == LicenseStatus.VALID
        assert result.source == "file"
        assert result.claims is not None
        assert result.claims.customer_id == "file-client"

    def test_expired_within_grace_period(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        issued_at = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="grace-client",
            installation_id="inst-grace",
            max_devices=5,
            tier="standard",
            valid_days=30,
            issued_at=issued_at,
        )
        expires_at = issued_at + 30 * 86400.0
        # 3 days after expiration -> inside 7-day grace window
        now_in_grace = expires_at + 3 * 86400.0

        manager = LicenseManager(public_key_pem=pub_pem, grace_period_days=7)
        result = manager.validate_token(token, now=now_in_grace)

        assert result.valid is True
        assert result.status == LicenseStatus.GRACE_PERIOD
        assert result.in_grace_period is True
        assert pytest.approx(result.grace_remaining_seconds, abs=1.0) == 4 * 86400.0

    def test_expired_outside_grace_period(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        issued_at = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="expired-client",
            installation_id="inst-exp",
            max_devices=2,
            tier="standard",
            valid_days=30,
            issued_at=issued_at,
        )
        expires_at = issued_at + 30 * 86400.0
        # 8 days after expiration -> outside 7-day grace window
        now_past_grace = expires_at + 8 * 86400.0

        manager = LicenseManager(public_key_pem=pub_pem, grace_period_days=7)
        result = manager.validate_token(token, now=now_past_grace)

        assert result.valid is False
        assert result.status == LicenseStatus.EXPIRED
        assert result.in_grace_period is False
        assert result.check_device_limit(1) is False

    def test_zero_grace_period_expires_immediately(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        issued_at = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="strict-client",
            installation_id="inst-strict",
            valid_days=10,
            issued_at=issued_at,
        )
        expires_at = issued_at + 10 * 86400.0
        manager = LicenseManager(public_key_pem=pub_pem, grace_period_days=0)
        result = manager.validate_token(token, now=expires_at + 60.0)

        assert result.valid is False
        assert result.status == LicenseStatus.EXPIRED

    def test_tampered_signature_rejected(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        now = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="legit-client",
            installation_id="inst-1",
            valid_days=30,
            issued_at=now - 60,
        )
        parts = token.split(".")
        # Flip characters in signature segment
        sig = parts[2]
        tampered_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
        tampered_token = f"{parts[0]}.{parts[1]}.{tampered_sig}"

        manager = LicenseManager(public_key_pem=pub_pem)
        result = manager.validate_token(tampered_token, now=now)

        assert result.valid is False
        assert result.status == LicenseStatus.INVALID

    def test_wrong_signing_key_rejected(self, ed25519_keys):
        _, pub_pem = ed25519_keys
        other_priv, _ = generate_keypair(algorithm="EdDSA")
        now = 1_780_000_000.0
        forged = issue_license(
            private_key_pem=other_priv,
            customer_id="attacker",
            installation_id="inst-x",
            valid_days=365,
            issued_at=now - 60,
        )
        manager = LicenseManager(public_key_pem=pub_pem)
        result = manager.validate_token(forged, now=now)

        assert result.valid is False
        assert result.status == LicenseStatus.INVALID

    def test_symmetric_or_none_algorithm_rejected(self, ed25519_keys):
        _, pub_pem = ed25519_keys
        now = 1_780_000_000.0
        payload = {
            "customer_id": "attacker",
            "installation_id": "inst-x",
            "max_devices": 99,
            "tier": "enterprise",
            "issued_at": int(now - 60),
            "expires_at": int(now + 86400),
        }
        hs_token = jwt.encode(payload, "arbitrary-hmac-secret-32-bytes!!", algorithm="HS256")
        none_token = jwt.encode(payload, None, algorithm="none")

        manager = LicenseManager(public_key_pem=pub_pem)
        for bad_token in (hs_token, none_token, "not.a.jwt"):
            res = manager.validate_token(bad_token, now=now)
            assert res.valid is False
            assert res.status == LicenseStatus.INVALID

    def test_missing_or_invalid_claims_rejected(self, ed25519_keys):
        priv_pem, pub_pem = ed25519_keys
        now = 1_780_000_000.0
        bad_payload = {
            "customer_id": "client",
            "installation_id": "inst",
            "max_devices": 0,  # invalid (< 1)
            "tier": "enterprise",
            "issued_at": int(now - 60),
            "expires_at": int(now + 86400),
        }
        bad_token = jwt.encode(bad_payload, priv_pem, algorithm="EdDSA")
        manager = LicenseManager(public_key_pem=pub_pem)
        result = manager.validate_token(bad_token, now=now)
        assert result.valid is False
        assert result.status == LicenseStatus.INVALID

    def test_online_check_network_failure_honors_offline_grace(self, ed25519_keys, monkeypatch):
        priv_pem, pub_pem = ed25519_keys
        issued_at = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="offline-grace",
            installation_id="inst-net",
            valid_days=30,
            issued_at=issued_at,
        )
        expires_at = issued_at + 30 * 86400.0
        now_in_grace = expires_at + 2 * 86400.0

        def _raise_connect_error(*args, **kwargs):
            raise httpx.ConnectError("license server unreachable")

        monkeypatch.setattr(httpx.Client, "post", _raise_connect_error)

        manager = LicenseManager(
            public_key_pem=pub_pem,
            grace_period_days=7,
            license_server_url="https://license.example.com",
        )
        result = manager.validate(license_key=token, now=now_in_grace)

        assert result.valid is True
        assert result.status == LicenseStatus.GRACE_PERIOD
        assert result.online_verified is False

    def test_online_revocation_blocks_otherwise_valid_jwt(self, ed25519_keys, monkeypatch):
        priv_pem, pub_pem = ed25519_keys
        now = 1_780_000_000.0
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id="revoked-client",
            installation_id="inst-rev",
            valid_days=30,
            issued_at=now - 60,
        )

        class _FakeResp:
            status_code = 200

            @staticmethod
            def json():
                return {"valid": False, "revoked": True, "reason": "Subscription cancelled"}

        monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: _FakeResp())

        manager = LicenseManager(
            public_key_pem=pub_pem,
            license_server_url="https://license.example.com",
        )
        result = manager.validate(license_key=token, now=now)

        assert result.valid is False
        assert result.status == LicenseStatus.INVALID
        assert "Subscription cancelled" in (result.reason or "")


class TestFastAPILicenseGateway:
    @pytest.mark.asyncio
    async def test_unlicensed_gateway_blocks_operational_endpoints_keeps_health(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("JARVIS_LICENSE_KEY", "")
        monkeypatch.setenv("JARVIS_LICENSE_FILE", str(tmp_path / "nonexistent.key"))
        reset_settings()

        app = create_app()
        headers = {"Authorization": "Bearer jarvis-dev-insecure-key-change-me"}

        async with lifespan(app):
            assert app.state.license_result.valid is False
            assert app.state.license_result.status == LicenseStatus.UNLICENSED

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                health = await client.get("/health", headers=headers)
                assert health.status_code == 200
                health_data = health.json()
                assert health_data["status"] == "unlicensed"
                assert health_data["licensed"] is False
                assert health_data["license_status"] == "unlicensed"

                for method, path in (
                    ("POST", "/api/chat/send"),
                    ("POST", "/api/chat/stream"),
                    ("POST", "/api/mcp/"),
                    ("GET", "/api/tasks/"),
                    ("POST", "/chat"),
                    ("POST", "/chat/stream"),
                    ("POST", "/mcp"),
                ):
                    resp = await client.request(method, path, headers=headers, json={})
                    assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}"
                    assert resp.json()["status"] == "unlicensed"

    @pytest.mark.asyncio
    async def test_expired_outside_grace_blocks_gateway(self, tmp_path, ed25519_keys, monkeypatch):
        priv_pem, pub_pem = ed25519_keys
        old_issued = time.time() - (45 * 86400.0)
        expired_token = issue_license(
            private_key_pem=priv_pem,
            customer_id="old-customer",
            installation_id="inst-old",
            valid_days=30,
            issued_at=old_issued,
        )
        monkeypatch.setattr("security.license_manager.EMBEDDED_PUBLIC_KEY_PEM", pub_pem)
        monkeypatch.setenv("JARVIS_LICENSE_KEY", expired_token)
        monkeypatch.setenv("JARVIS_LICENSE_GRACE_DAYS", "7")
        reset_settings()

        app = create_app()
        headers = {"Authorization": "Bearer jarvis-dev-insecure-key-change-me"}

        async with lifespan(app):
            assert app.state.license_result.valid is False
            assert app.state.license_result.status == LicenseStatus.EXPIRED

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                health = await client.get("/health", headers=headers)
                assert health.status_code == 200
                assert health.json()["status"] == "unlicensed"
                assert health.json()["license_status"] == "expired"

                tasks_resp = await client.get("/api/tasks/", headers=headers)
                assert tasks_resp.status_code == 403

    @pytest.mark.asyncio
    async def test_grace_period_keeps_gateway_operational(self, ed25519_keys, monkeypatch):
        priv_pem, pub_pem = ed25519_keys
        # Expired 2 days ago (valid for 10 days starting 12 days ago)
        issued_at = time.time() - (12 * 86400.0)
        grace_token = issue_license(
            private_key_pem=priv_pem,
            customer_id="grace-customer",
            installation_id="inst-grace",
            tier="standard",
            valid_days=10,
            issued_at=issued_at,
        )
        monkeypatch.setattr("security.license_manager.EMBEDDED_PUBLIC_KEY_PEM", pub_pem)
        monkeypatch.setenv("JARVIS_LICENSE_KEY", grace_token)
        monkeypatch.setenv("JARVIS_LICENSE_GRACE_DAYS", "7")
        reset_settings()

        app = create_app()
        headers = {"Authorization": "Bearer jarvis-dev-insecure-key-change-me"}

        async with lifespan(app):
            assert app.state.license_result.valid is True
            assert app.state.license_result.status == LicenseStatus.GRACE_PERIOD

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                health = await client.get("/health", headers=headers)
                assert health.status_code == 200
                data = health.json()
                assert data["status"] == "healthy"
                assert data["licensed"] is True
                assert data["license_status"] == "grace_period"
                assert data["license_tier"] == "standard"

                # Operational route is NOT blocked by LicenseEnforcementMiddleware
                tools_resp = await client.get("/tools", headers=headers)
                assert tools_resp.status_code == 200


class TestGenerateLicenseCLI:
    def test_cli_keygen_and_issue_end_to_end(self, tmp_path):
        priv_path = tmp_path / "priv.pem"
        pub_path = tmp_path / "pub.pem"
        out_license = tmp_path / "license.key"

        assert cli_main([
            "keygen",
            "--alg", "EdDSA",
            "--private-out", str(priv_path),
            "--public-out", str(pub_path),
        ]) == 0
        assert priv_path.is_file()
        assert pub_path.is_file()

        assert cli_main([
            "issue",
            "--private-key", str(priv_path),
            "--customer-id", "cli-customer",
            "--installation-id", "cli-inst",
            "--max-devices", "8",
            "--tier", "enterprise",
            "--days", "365",
            "--out", str(out_license),
        ]) == 0
        assert out_license.is_file()

        manager = LicenseManager(public_key_pem=pub_path.read_text(encoding="utf-8"))
        token = out_license.read_text(encoding="utf-8").strip()
        result = manager.validate_token(token)
        assert result.valid is True
        assert result.claims is not None
        assert result.claims.customer_id == "cli-customer"
        assert result.claims.max_devices == 8
        assert result.claims.tier == LicenseTier.ENTERPRISE
