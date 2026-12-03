"""TLS/mTLS configuration helpers for JARVIS (Phase 1B).

This module provides utilities to configure TLS for the JARVIS server and
CORE→SERVER communication. In development mode, TLS is optional. In
production, TLS should always be enabled.

Environment variables
---------------------
JARVIS_TLS_CERT  : Path to PEM certificate file (server and mTLS).
JARVIS_TLS_KEY   : Path to PEM private key file.
JARVIS_TLS_CA    : Path to CA bundle for mTLS client verification.
                   Set to enforce mutual TLS (mTLS) on all connections.

Usage (uvicorn)
---------------
To enable TLS in production:

    uvicorn server.app:create_app \\
        --ssl-keyfile  $JARVIS_TLS_KEY  \\
        --ssl-certfile $JARVIS_TLS_CERT \\
        --ssl-ca-certs $JARVIS_TLS_CA   # optional — enables mTLS

Or programmatically via ``build_ssl_context()`` with Uvicorn's ``ssl_context_factory``:

    import uvicorn
    from security.tls import build_ssl_context
    if build_ssl_context():
        uvicorn.run(
            "server.app:create_app",
            factory=True,
            ssl_context_factory=lambda _cfg, _default: build_ssl_context(),
        )
"""

import os
import ssl
from typing import Optional

from core.logger import get_logger

logger = get_logger("jarvis.security.tls")

_INSECURE_ENV = {"development", "dev", "test"}


def tls_configured() -> bool:
    """Return True when both cert and key env vars are set."""
    return bool(os.environ.get("JARVIS_TLS_CERT")) and bool(
        os.environ.get("JARVIS_TLS_KEY")
    )


def build_ssl_context() -> Optional[ssl.SSLContext]:
    """Build and return an SSL context from environment variables.

    Returns None when no TLS certificate/key is configured (development
    mode). In production, raises RuntimeError if TLS is not configured.

    Raises ``FileNotFoundError`` or ``ssl.SSLError`` when paths are set
    but files are missing or invalid — this is intentional fail-closed
    behaviour.
    """
    cert_path = os.environ.get("JARVIS_TLS_CERT", "").strip()
    key_path = os.environ.get("JARVIS_TLS_KEY", "").strip()
    ca_path = os.environ.get("JARVIS_TLS_CA", "").strip()
    env = os.environ.get("JARVIS_ENV", "development").lower()

    if not cert_path or not key_path:
        if env not in _INSECURE_ENV:
            raise RuntimeError(
                "TLS is required in production. Set JARVIS_TLS_CERT and "
                "JARVIS_TLS_KEY."
            )
        logger.warning(
            "TLS is not configured (JARVIS_TLS_CERT / JARVIS_TLS_KEY not set). "
            "Running without TLS (development mode)."
        )
        return None

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

    if ca_path:
        # mTLS: verify client certificates
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=ca_path)
        logger.info("mTLS enabled — client certificates required (CA: %s)", ca_path)
    else:
        ctx.verify_mode = ssl.CERT_NONE
        logger.info("TLS enabled (server-side only, cert: %s)", cert_path)

    return ctx


def build_client_ssl_context(verify: bool = True) -> ssl.SSLContext:
    """Build an SSL context for outbound HTTPS connections (CORE→SERVER).

    Args:
        verify: When True (default), verify the server certificate against
                the CA bundle in ``JARVIS_TLS_CA`` or the system CA store.
                Set False only for local development with self-signed certs.
    """
    ctx = ssl.create_default_context()
    ca_path = os.environ.get("JARVIS_TLS_CA", "").strip()
    if ca_path:
        ctx.load_verify_locations(cafile=ca_path)

    client_cert = os.environ.get("JARVIS_TLS_CERT", "").strip()
    client_key = os.environ.get("JARVIS_TLS_KEY", "").strip()
    if client_cert and client_key:
        ctx.load_cert_chain(certfile=client_cert, keyfile=client_key)

    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        logger.warning("SSL certificate verification disabled — development only")

    return ctx
