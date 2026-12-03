"""Anonymous Sessions API Router — /api/anon/sessions.

Implements session identity derived from trusted device authentication.
The SERVER is the authority for issuing and validating anon_session_id.

Flow:
  1. An authenticated CORE (node auth + device token) requests a new anon session.
  2. SERVER generates a cryptographically secure token via secrets.token_urlsafe.
  3. SERVER stores ONLY the SHA-256 hash of the token in the anon_sessions table.
  4. SERVER returns the raw token ONCE in the response body.
  5. CORE stores the token securely and presents it in future requests via
     the X-Anon-Session-Token header.
  6. SERVER validates incoming tokens by hashing and comparing against stored hashes.

The anon_sessions table is the single source of truth.  The conversations
table is NEVER queried to validate anon tokens.
"""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from core.logger import get_logger
from security.auth import (
    AnonSessionIdentity,
    DeviceIdentity,
    require_anon_session,
    require_device_identity,
)
from memory.sqlite_provider import SQLiteMemoryProvider

logger = get_logger("jarvis.routers.anon")

router = APIRouter(prefix="/api/anon", tags=["anon_sessions"])

_memory: Optional[SQLiteMemoryProvider] = None

# Default session TTL: 7 days
_SESSION_TTL_DAYS = 7


def _get_memory() -> SQLiteMemoryProvider:
    global _memory
    if _memory is None:
        _memory = SQLiteMemoryProvider()
    return _memory


def _hash_token(raw_token: str) -> str:
    """SHA-256 hash of the raw token for storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class AnonSessionCreateRequest(BaseModel):
    """Request to create a new anonymous session."""
    title: Optional[str] = Field(default=None, description="Optional conversation title")


class AnonSessionResponse(BaseModel):
    """Response after creating an anonymous session."""
    session_id: str
    expires_at: str
    # Token is returned ONLY on creation — never again
    token: Optional[str] = None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/sessions", response_model=AnonSessionResponse)
async def create_anon_session(
    request: AnonSessionCreateRequest,
    identity: DeviceIdentity = Depends(require_device_identity),
) -> AnonSessionResponse:
    """Create a new anonymous session.

    Authentication: Node auth (API key) + Device token (require_device_identity).
    The endpoint does NOT require an existing anon session token —
    it CREATES one.

    Returns the session_id and a one-time raw token.
    """
    mem = _get_memory()
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=_SESSION_TTL_DAYS)).isoformat()

    # Generate cryptographically secure token
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    session_id = f"sess-{uuid.uuid4().hex[:12]}"

    try:
        conn = await mem._get_connection()
        # Ensure anon_sessions table exists
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS anon_sessions (
                session_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                device_id TEXT NOT NULL,
                owner_id TEXT,
                conversation_id TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
        """)

        await conn.execute(
            """INSERT INTO anon_sessions
               (session_id, token_hash, device_id, owner_id, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, token_hash, identity.device_id,
             identity.owner_id, now.isoformat(), expires_at),
        )
        await conn.commit()
    except Exception:
        logger.error("Failed to create anonymous session", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")

    logger.info("Anonymous session created: %s for device %s", session_id, identity.device_id)

    return AnonSessionResponse(
        session_id=session_id,
        expires_at=expires_at,
        token=raw_token,  # Returned ONCE
    )


@router.get("/sessions")
async def list_anon_sessions(
    anon_identity: AnonSessionIdentity = Depends(require_anon_session),
) -> List[Dict[str, Any]]:
    """List active anonymous sessions for the authenticated session's device."""
    mem = _get_memory()
    device_id = anon_identity.device_id

    try:
        conn = await mem._get_connection()
        active = await conn.execute(
            "SELECT session_id, created_at, expires_at FROM anon_sessions "
            "WHERE device_id = ? AND revoked_at IS NULL AND expires_at > ?",
            (device_id, datetime.now(timezone.utc).isoformat()),
        )
        rows = await active.fetchall()

        return [
            {
                "session_id": row[0],
                "created_at": row[1],
                "expires_at": row[2],
            }
            for row in rows
        ]
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to list anonymous sessions", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/sessions/{session_id}/revoke")
async def revoke_anon_session(
    session_id: str,
    anon_identity: AnonSessionIdentity = Depends(require_anon_session),
) -> Dict[str, str]:
    """Revoke an anonymous session.

    The caller must present a valid anon session token that belongs to
    the same device as the session being revoked.  Revocation does NOT
    delete historical data — it only blocks future operations.
    """
    mem = _get_memory()
    caller_device = anon_identity.device_id

    try:
        conn = await mem._get_connection()
        # Verify target session belongs to the same device
        target = await conn.execute(
            "SELECT device_id FROM anon_sessions WHERE session_id = ?",
            (session_id,),
        )
        target_row = await target.fetchone()
        if not target_row:
            raise HTTPException(status_code=404, detail="Session not found")

        if target_row[0] != caller_device:
            raise HTTPException(status_code=403, detail="Session does not belong to your device")

        # Revoke
        now = datetime.now(timezone.utc).isoformat()
        await conn.execute(
            "UPDATE anon_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
            (now, session_id),
        )
        await conn.commit()

        return {"status": "revoked", "session_id": session_id}
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to revoke anonymous session", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
