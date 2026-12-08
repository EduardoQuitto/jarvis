"""Commercial license validation (offline JWT + optional online verification).

Validates asymmetrically signed JWT licenses (EdDSA/Ed25519 or RS256) using
only the embedded public key so private signing keys are never distributed.
Supports a configurable grace period (default 7 days) after expiration or
when an optional online license server is unreachable.
"""

from __future__ import annotations

import time
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Tuple

import httpx
import jwt
from jwt import InvalidTokenError
from pydantic import BaseModel, Field, field_validator

from core.config import get_settings
from core.logger import get_logger

logger = get_logger("jarvis.security.license")

# Public key embedded for offline verification (Ed25519 SubjectPublicKeyInfo PEM).
# Corresponding private key is NEVER stored in the repository or distributed.
EMBEDDED_PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAKX2B/2hGLLrJSLgRtU9ND5Os74JcaMCfADp8znAVqwI=
-----END PUBLIC KEY-----"""

ALLOWED_JWT_ALGORITHMS: Tuple[str, ...] = ("EdDSA", "RS256")
DEFAULT_GRACE_PERIOD_DAYS = 7
_CLOCK_SKEW_SECONDS = 60.0


class LicenseTier(str, Enum):
    """Commercial licensing tiers."""

    STANDARD = "standard"
    ENTERPRISE = "enterprise"


class LicenseStatus(str, Enum):
    """Outcome states for license validation."""

    VALID = "valid"
    GRACE_PERIOD = "grace_period"
    EXPIRED = "expired"
    INVALID = "invalid"
    UNLICENSED = "unlicensed"


class LicenseClaims(BaseModel):
    """Validated commercial license JWT payload claims."""

    customer_id: str = Field(..., min_length=1)
    installation_id: str = Field(..., min_length=1)
    max_devices: int = Field(..., ge=1)
    tier: LicenseTier
    issued_at: float
    expires_at: float

    @field_validator("customer_id", "installation_id")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Claim must not be empty")
        return stripped

    @field_validator("expires_at")
    @classmethod
    def _validate_expiry_after_issue(cls, value: float, info) -> float:
        issued_at = info.data.get("issued_at")
        if issued_at is not None and value <= issued_at:
            raise ValueError("expires_at must be greater than issued_at")
        return float(value)


class LicenseValidationResult(BaseModel):
    """Structured result returned by LicenseManager validation."""

    valid: bool
    status: LicenseStatus
    in_grace_period: bool = False
    grace_remaining_seconds: float = 0.0
    claims: Optional[LicenseClaims] = None
    reason: Optional[str] = None
    source: Optional[str] = None
    online_verified: Optional[bool] = None

    def check_device_limit(self, active_devices: int) -> bool:
        """Return True if active_devices is within the licensed max_devices quota."""
        if not self.valid or self.claims is None:
            return False
        return active_devices <= self.claims.max_devices


def resolve_license_token(
    license_key: str = "",
    license_file: str = "license.key",
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve raw license JWT from env string or key file.

    Returns ``(token, source)`` where source is ``"env"``, ``"file"``, or ``None``.
    """
    if license_key and license_key.strip():
        return license_key.strip(), "env"

    if license_file and license_file.strip():
        path = Path(license_file.strip())
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                logger.warning("Failed to read license file %s: %s", path, exc)
                return None, None
            if content:
                return content, "file"

    return None, None


class LicenseManager:
    """Asymmetric JWT license validator with offline-first grace period."""

    def __init__(
        self,
        public_key_pem: Optional[str] = None,
        grace_period_days: int = DEFAULT_GRACE_PERIOD_DAYS,
        license_server_url: str = "",
        online_timeout: float = 5.0,
    ) -> None:
        self.public_key_pem = (public_key_pem or EMBEDDED_PUBLIC_KEY_PEM).strip()
        self.grace_period_days = max(0, int(grace_period_days))
        self.license_server_url = (license_server_url or "").strip().rstrip("/")
        self.online_timeout = online_timeout

    def validate_token(
        self,
        token: Optional[str],
        *,
        source: Optional[str] = None,
        now: Optional[float] = None,
    ) -> LicenseValidationResult:
        """Validate a raw JWT license token offline."""
        if not token or not token.strip():
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.UNLICENSED,
                reason="No license key configured",
                source=source,
            )

        raw_token = token.strip()
        try:
            header = jwt.get_unverified_header(raw_token)
        except InvalidTokenError as exc:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                reason=f"Malformed license token header: {exc}",
                source=source,
            )

        alg = header.get("alg")
        if alg not in ALLOWED_JWT_ALGORITHMS:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                reason=f"Unsupported or disallowed JWT algorithm: {alg!r}",
                source=source,
            )

        try:
            payload: dict[str, Any] = jwt.decode(
                raw_token,
                self.public_key_pem,
                algorithms=list(ALLOWED_JWT_ALGORITHMS),
                options={
                    "verify_signature": True,
                    "verify_exp": False,
                    "verify_nbf": False,
                },
            )
        except InvalidTokenError as exc:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                reason=f"License signature or format invalid: {exc}",
                source=source,
            )
        except Exception as exc:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                reason=f"License cryptographic verification failed: {exc}",
                source=source,
            )

        try:
            claims = LicenseClaims.model_validate(payload)
        except Exception as exc:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                reason=f"Invalid license claims: {exc}",
                source=source,
            )

        current_ts = float(now if now is not None else time.time())
        if claims.issued_at > current_ts + _CLOCK_SKEW_SECONDS:
            return LicenseValidationResult(
                valid=False,
                status=LicenseStatus.INVALID,
                claims=claims,
                reason="License issued_at timestamp is in the future",
                source=source,
            )

        if current_ts <= claims.expires_at:
            return LicenseValidationResult(
                valid=True,
                status=LicenseStatus.VALID,
                in_grace_period=False,
                grace_remaining_seconds=0.0,
                claims=claims,
                source=source,
            )

        grace_seconds = self.grace_period_days * 86400.0
        grace_deadline = claims.expires_at + grace_seconds
        if grace_seconds > 0 and current_ts <= grace_deadline:
            remaining = max(0.0, grace_deadline - current_ts)
            logger.warning(
                "Commercial license for customer=%s expired; operating in grace period (%.1f hours remaining)",
                claims.customer_id,
                remaining / 3600.0,
            )
            return LicenseValidationResult(
                valid=True,
                status=LicenseStatus.GRACE_PERIOD,
                in_grace_period=True,
                grace_remaining_seconds=remaining,
                claims=claims,
                reason="License expired; operating within grace period",
                source=source,
            )

        return LicenseValidationResult(
            valid=False,
            status=LicenseStatus.EXPIRED,
            in_grace_period=False,
            grace_remaining_seconds=0.0,
            claims=claims,
            reason="License has expired beyond the allowed grace period",
            source=source,
        )

    def _apply_online_response(
        self,
        offline_result: LicenseValidationResult,
        data: dict[str, Any],
    ) -> LicenseValidationResult:
        """Merge an online license verification response with offline JWT checks."""
        if data.get("revoked") is True or data.get("valid") is False:
            reason = str(data.get("reason") or "License revoked or rejected by license server")
            return offline_result.model_copy(
                update={
                    "valid": False,
                    "status": LicenseStatus.INVALID,
                    "in_grace_period": False,
                    "grace_remaining_seconds": 0.0,
                    "reason": reason,
                    "online_verified": False,
                }
            )
        return offline_result.model_copy(update={"online_verified": True})

    def validate(
        self,
        *,
        license_key: str = "",
        license_file: str = "license.key",
        now: Optional[float] = None,
    ) -> LicenseValidationResult:
        """Synchronously resolve and validate the license (offline-first)."""
        token, source = resolve_license_token(license_key, license_file)
        result = self.validate_token(token, source=source, now=now)
        if not result.valid or not self.license_server_url or not token:
            return result

        try:
            with httpx.Client(timeout=self.online_timeout) as client:
                resp = client.post(
                    f"{self.license_server_url}/verify",
                    json={
                        "token": token,
                        "installation_id": result.claims.installation_id if result.claims else "",
                    },
                )
                if resp.status_code == 200:
                    return self._apply_online_response(result, resp.json())
                logger.warning(
                    "Online license server returned HTTP %s; falling back to offline grace check",
                    resp.status_code,
                )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.warning(
                "Online license check failed (%s); falling back to offline validation",
                exc,
            )
        return result.model_copy(update={"online_verified": False})

    async def avalidate(
        self,
        *,
        license_key: str = "",
        license_file: str = "license.key",
        now: Optional[float] = None,
    ) -> LicenseValidationResult:
        """Asynchronously resolve and validate the license (offline-first)."""
        token, source = resolve_license_token(license_key, license_file)
        result = self.validate_token(token, source=source, now=now)
        if not result.valid or not self.license_server_url or not token:
            return result

        try:
            async with httpx.AsyncClient(timeout=self.online_timeout) as client:
                resp = await client.post(
                    f"{self.license_server_url}/verify",
                    json={
                        "token": token,
                        "installation_id": result.claims.installation_id if result.claims else "",
                    },
                )
                if resp.status_code == 200:
                    return self._apply_online_response(result, resp.json())
                logger.warning(
                    "Online license server returned HTTP %s; falling back to offline grace check",
                    resp.status_code,
                )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.warning(
                "Online license check failed (%s); falling back to offline validation",
                exc,
            )
        return result.model_copy(update={"online_verified": False})


def get_license_manager() -> LicenseManager:
    """Build a LicenseManager configured from active Settings."""
    settings = get_settings()
    return LicenseManager(
        grace_period_days=settings.license_grace_days,
        license_server_url=settings.license_server_url,
    )


def validate_current_license(now: Optional[float] = None) -> LicenseValidationResult:
    """Synchronously validate the active node license from Settings."""
    settings = get_settings()
    manager = get_license_manager()
    return manager.validate(
        license_key=settings.license_key,
        license_file=settings.license_file,
        now=now,
    )


async def avalidate_current_license(now: Optional[float] = None) -> LicenseValidationResult:
    """Asynchronously validate the active node license from Settings."""
    settings = get_settings()
    manager = get_license_manager()
    return await manager.avalidate(
        license_key=settings.license_key,
        license_file=settings.license_file,
        now=now,
    )
