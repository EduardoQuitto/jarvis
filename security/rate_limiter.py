"""Rate limiting middleware for JARVIS (Lot 6).

Implements a sliding-window rate limiter that tracks requests per identity
(device token hash, API key hash, or remote IP) and per endpoint group.

Sensitive endpoints (authentication, session creation) get stricter limits.
"""

import hashlib
import time
import threading
from collections import defaultdict
from typing import Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from core.logger import get_logger

logger = get_logger("jarvis.security.rate_limiter")

# Default limits (configurable via env)
DEFAULT_RPM = 60          # requests per minute
DEFAULT_BURST = 10        # burst allowance above RPM
SENSITIVE_RPM = 10        # stricter limit for auth endpoints

# Endpoints that get the stricter limit
_SENSITIVE_PREFIXES = (
    "/api/anon/sessions",
    "/api/chat/confirm",
)


class _TokenBucket:
    """Thread-safe token bucket for one identity."""

    __slots__ = ("capacity", "tokens", "refill_rate", "last_refill", "lock")

    def __init__(self, capacity: int, refill_per_second: float) -> None:
        self.capacity = capacity
        self.tokens = float(capacity)
        self.refill_rate = refill_per_second
        self.last_refill = time.monotonic()
        self.lock = threading.Lock()

    def consume(self) -> bool:
        """Try to consume one token.  Returns True if allowed."""
        with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_refill
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_rate)
            self.last_refill = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False

    @property
    def retry_after(self) -> int:
        """Seconds until the next token is available."""
        with self.lock:
            if self.tokens >= 1.0:
                return 0
            deficit = 1.0 - self.tokens
            return max(1, int(deficit / self.refill_rate) + 1)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """FastAPI/Starlette middleware that enforces per-identity rate limits."""

    def __init__(self, app, rpm: int = DEFAULT_RPM, burst: int = DEFAULT_BURST):
        super().__init__(app)
        self.rpm = rpm
        self.burst = burst
        self._buckets: dict[str, _TokenBucket] = defaultdict(
            lambda: _TokenBucket(
                capacity=self.burst + self.rpm,
                refill_per_second=self.rpm / 60.0,
            )
        )
        self._sensitive_buckets: dict[str, _TokenBucket] = defaultdict(
            lambda: _TokenBucket(
                capacity=SENSITIVE_RPM,
                refill_per_second=SENSITIVE_RPM / 60.0,
            )
        )
        self._cleanup_lock = threading.Lock()
        self._last_cleanup = time.monotonic()

    def _identity_key(self, request: Request) -> str:
        """Extract a stable identity key from the request."""
        # Prefer device token hash > auth header hash > client IP
        device_token = request.headers.get("x-device-token", "")
        if device_token:
            return "dev:" + hashlib.sha256(device_token.encode()).hexdigest()[:16]

        auth = request.headers.get("authorization", "")
        if auth:
            return "auth:" + hashlib.sha256(auth.encode()).hexdigest()[:16]

        client_host = request.client.host if request.client else "unknown"
        return "ip:" + client_host

    def _is_sensitive(self, path: str) -> bool:
        return any(path.startswith(p) for p in _SENSITIVE_PREFIXES)

    async def dispatch(self, request: Request, call_next):
        # Skip rate limiting for health checks
        if request.url.path in ("/api/health", "/api/health/telemetry", "/docs", "/openapi.json"):
            return await call_next(request)

        identity = self._identity_key(request)
        path = request.url.path

        # Check sensitive bucket first
        if self._is_sensitive(path):
            bucket = self._sensitive_buckets[identity]
            if not bucket.consume():
                logger.warning(
                    "Rate limit exceeded (sensitive) for %s on %s",
                    identity[:20], path,
                )
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests"},
                    headers={"Retry-After": str(bucket.retry_after)},
                )

        # Check general bucket
        bucket = self._buckets[identity]
        if not bucket.consume():
            logger.warning(
                "Rate limit exceeded for %s on %s", identity[:20], path,
            )
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests"},
                headers={"Retry-After": str(bucket.retry_after)},
            )

        # Periodic cleanup of stale buckets (every 5 minutes)
        self._maybe_cleanup()

        return await call_next(request)

    def _maybe_cleanup(self) -> None:
        """Evict buckets that haven't been used in 10+ minutes."""
        now = time.monotonic()
        if now - self._last_cleanup < 300:
            return
        with self._cleanup_lock:
            if now - self._last_cleanup < 300:
                return
            self._last_cleanup = now
            cutoff = now - 600
            for store in (self._buckets, self._sensitive_buckets):
                stale = [
                    k for k, v in store.items()
                    if v.last_refill < cutoff
                ]
                for k in stale:
                    del store[k]
