"""Authentication and authorization utilities for inter-node communication."""

import hmac
from dataclasses import dataclass
from typing import Optional
from fastapi import Depends, Header, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.config import TrustedDeviceConfig, get_settings

security_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class DeviceIdentity:
    """Authenticated device identity derived from the SERVER-side registry."""

    device_id: str
    descriptor: TrustedDeviceConfig
    owner_id: Optional[str] = None


def resolve_trusted_device(token: Optional[str]) -> Optional[DeviceIdentity]:
    """Resolve an individual device token without leaking the token itself."""
    if not token:
        return None
    provided = token.strip()
    if not provided:
        return None

    match: Optional[DeviceIdentity] = None
    for device_id, descriptor in get_settings().trusted_devices.items():
        expected = descriptor.token.get_secret_value()
        if hmac.compare_digest(provided, expected):
            if match is not None:
                return None
            match = DeviceIdentity(
                device_id=device_id,
                descriptor=descriptor,
                owner_id=descriptor.owner_id,
            )
    return match


def verify_api_key(provided_key: Optional[str]) -> bool:
    """Compare provided key against configured API key using constant-time comparison."""
    if not provided_key:
        return False
    expected_key = get_settings().api_key
    return hmac.compare_digest(provided_key.strip(), expected_key.strip())


def verify_operator_token(provided_token: Optional[str]) -> bool:
    """Compare provided operator token against configured operator token using constant-time comparison.

    Fail-closed: returns False when no token is provided or when the operator
    credential is not configured (operator_token is None/empty).
    """
    if not provided_token:
        return False
    expected_token = get_settings().operator_token
    if not expected_token:
        return False
    return hmac.compare_digest(
        provided_token.strip(), expected_token.get_secret_value().strip()
    )


async def require_operator_auth(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security_bearer)
) -> str:
    """FastAPI dependency to enforce operator/administrator authentication.

    Uses a dedicated credential (JARVIS_OPERATOR_TOKEN), separate from the node
    API key. Node authentication alone does NOT grant operator authority.
    """
    if not credentials or not verify_operator_token(credentials.credentials):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing operator authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


async def require_node_auth(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_bearer)) -> str:
    """FastAPI dependency to enforce Bearer token / API key authentication."""
    if not credentials or not verify_api_key(credentials.credentials):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing node authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


async def require_device_identity(
    x_device_token: Optional[str] = Header(default=None, alias="X-Device-Token"),
    _node_token: str = Depends(require_node_auth),
) -> DeviceIdentity:
    """Enforce node auth plus an individually provisioned device token.

    Returns a DeviceIdentity with owner_id=None regardless of what is
    configured on the descriptor. Use ``require_owned_device_identity``
    when the caller needs ownership context.
    """
    if not x_device_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing device authentication token",
        )
    identity = resolve_trusted_device(x_device_token)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unknown or invalid device token",
        )
    # Strip owner from generic device identity; callers that need owner must
    # use require_owned_device_identity instead.
    return DeviceIdentity(
        device_id=identity.device_id,
        descriptor=identity.descriptor,
        owner_id=None,
    )


async def require_owned_device_identity(
    x_device_token: Optional[str] = Header(default=None, alias="X-Device-Token"),
    _node_token: str = Depends(require_node_auth),
) -> DeviceIdentity:
    """Enforce node auth plus device token with a valid owner_id.

    Reuses device authentication and additionally rejects any device that
    does not have an owner_id assigned in the SERVER-side trusted device
    descriptor. Fail-closed: missing token, unknown token, or absent owner
    all result in an HTTP error.
    """
    if not x_device_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing device authentication token",
        )
    identity = resolve_trusted_device(x_device_token)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unknown or invalid device token",
        )
    if not identity.owner_id or not identity.owner_id.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Device has no owner assigned",
        )
    return identity

@dataclass(frozen=True)
class AnonSessionIdentity:
    """Identity returned by require_anon_session, derived from the anon_sessions table.

    ``anon_session_id`` is the server-issued session_id (never the raw token).
    ``owner_id`` and ``device_id`` come from the validated ``anon_sessions`` row.
    """
    anon_session_id: str
    owner_id: Optional[str] = None
    device_id: Optional[str] = None
    conversation_id: Optional[str] = None


async def require_anon_session(
    x_anon_session_token: Optional[str] = Header(default=None, alias="X-Anon-Session-Token"),
    x_device_token: Optional[str] = Header(default=None, alias="X-Device-Token"),
    _node_token: str = Depends(require_node_auth),
) -> AnonSessionIdentity:
    """Enforce anonymous session token authentication against ``anon_sessions``.

    Validates:
      1. Node authentication (Bearer API key).
      2. Presence of ``X-Anon-Session-Token``.
      3. SHA-256 hash lookup in ``anon_sessions`` (raw token is never stored).
      4. Session is not revoked (``revoked_at IS NULL``) and not expired.
      5. If ``X-Device-Token`` is supplied, it must resolve to the same device_id.

    Fail-closed: missing, unknown, expired, or revoked tokens result in 401.
    """
    import hashlib
    from datetime import datetime, timezone

    if not x_anon_session_token or not x_anon_session_token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing anonymous session token",
        )

    token_hash = hashlib.sha256(x_anon_session_token.strip().encode("utf-8")).hexdigest()

    from memory.sqlite_provider import SQLiteMemoryProvider
    mem = SQLiteMemoryProvider()
    conn = await mem._get_connection()
    cursor = await conn.execute(
        "SELECT session_id, device_id, owner_id, conversation_id, expires_at, revoked_at "
        "FROM anon_sessions WHERE token_hash = ?",
        (token_hash,),
    )
    row = await cursor.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or unknown anonymous session token",
        )

    session_id, device_id, owner_id, conversation_id, expires_at, revoked_at = row

    if revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Anonymous session has been revoked",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    if expires_at and expires_at <= now_iso:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Anonymous session has expired",
        )

    if x_device_token:
        dev_identity = resolve_trusted_device(x_device_token)
        if dev_identity is None or dev_identity.device_id != device_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Device token does not match anonymous session",
            )

    return AnonSessionIdentity(
        anon_session_id=session_id,
        owner_id=owner_id,
        device_id=device_id,
        conversation_id=conversation_id,
    )


async def require_conversation_identity(
    x_anon_session_token: Optional[str] = Header(default=None, alias="X-Anon-Session-Token"),
    x_device_token: Optional[str] = Header(default=None, alias="X-Device-Token"),
    _node_token: str = Depends(require_node_auth),
):
    """Resolve either an anonymous session or an owned device into a TrustedExecutionContext.

    Fail-closed: requires node auth plus either a valid ``X-Anon-Session-Token``
    or a valid ``X-Device-Token`` belonging to an owned device.
    """
    from core.execution_context import TrustedExecutionContext

    if x_anon_session_token:
        anon = await require_anon_session(
            x_anon_session_token=x_anon_session_token,
            x_device_token=x_device_token,
            _node_token=_node_token,
        )
        return TrustedExecutionContext(
            device_id=anon.device_id or "",
            descriptor=TrustedDeviceConfig(),
            owner_id=None,
            anon_session_id=anon.anon_session_id,
        )

    owned = await require_owned_device_identity(
        x_device_token=x_device_token,
        _node_token=_node_token,
    )
    return TrustedExecutionContext(
        device_id=owned.device_id,
        descriptor=owned.descriptor,
        owner_id=owned.owner_id,
    )


async def optional_node_auth(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_bearer)) -> Optional[str]:
    """FastAPI dependency that enforces auth in production but allows unauthenticated access in development.

    In development mode, returns None if no credentials provided.
    In production mode, behaves identically to require_node_auth.
    """
    settings = get_settings()
    if not settings.is_production:
        if credentials and verify_api_key(credentials.credentials):
            return credentials.credentials
        return None
    return await require_node_auth(credentials=credentials)
