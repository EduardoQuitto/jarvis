"""FastAPI Application factory and configuration."""

import logging
import traceback
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from security.license_manager import avalidate_current_license, validate_current_license
from security.rate_limiter import RateLimitMiddleware

from core.config import get_settings
from core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ConfigurationError,
    IdentityRequiredError,
    InvalidStateError,
    JarvisError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from tools.registry import get_tool_registry
from tools import register_default_tools
from server.routers.health import router as health_router
from server.routers.system import router as system_router
from server.routers.tools import router as tools_router
from server.routers.chat import router as chat_router
from server.routers.tasks import router as tasks_router
from server.routers.devices import router as devices_router
from server.routers.memory import router as memory_router
from server.routers.conversations import router as conversations_router
from server.routers.anon import router as anon_router
from server.routers.confirmations import router as confirmations_router
from server.routers.internal import router as internal_router
from server.routers.llm import router as llm_router
from server.routers.mcp import router as mcp_router

_app_logger = logging.getLogger("jarvis.server.app")

_UNLICENSED_ALLOWED_PATHS = frozenset({"/health"})


class LicenseEnforcementMiddleware(BaseHTTPMiddleware):
    """Fail-closed middleware blocking operational endpoints without a valid license."""

    async def dispatch(self, request: Request, call_next):
        if request.url.path in _UNLICENSED_ALLOWED_PATHS:
            return await call_next(request)

        license_result = getattr(request.app.state, "license_result", None)
        if license_result is None:
            license_result = validate_current_license()
            request.app.state.license_result = license_result

        if not license_result.valid:
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Valid commercial license required",
                    "status": "unlicensed",
                    "reason": license_result.reason or license_result.status.value,
                },
            )
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle event handler for startup and shutdown."""
    # Startup: Verify commercial license (offline-first, non-crashing so /health reports status)
    license_result = await avalidate_current_license()
    app.state.license_result = license_result
    if not license_result.valid:
        _app_logger.error(
            "JARVIS starting in UNLICENSED mode (%s): %s. Operational endpoints are blocked.",
            license_result.status.value,
            license_result.reason,
        )
    elif license_result.in_grace_period:
        _app_logger.warning(
            "JARVIS license expired; running in grace period (%.1f hours remaining).",
            license_result.grace_remaining_seconds / 3600.0,
        )
    else:
        _app_logger.info(
            "Commercial license verified (customer=%s, tier=%s, max_devices=%d).",
            license_result.claims.customer_id if license_result.claims else "unknown",
            license_result.claims.tier.value if license_result.claims else "unknown",
            license_result.claims.max_devices if license_result.claims else 0,
        )

    # Startup: Ensure default tools are registered
    registry = get_tool_registry()
    register_default_tools(registry)
    # Startup: CORE auto-registers on the SERVER when configured.
    # Non-blocking: registration + heartbeat run in a background task,
    # so startup never waits on the SERVER.
    from core.network.node_presence import NodePresenceManager
    presence = NodePresenceManager.from_settings()
    if presence is not None:
        app.state.presence = presence
        await presence.start()
    yield
    app.state.license_result = None
    # Shutdown: stop presence first (cancel heartbeat task, no orphans)
    presence = getattr(app.state, "presence", None)
    if presence is not None:
        await presence.stop()
        app.state.presence = None
    # Shutdown: close any lingering aiosqlite connections
    import gc
    import core.orchestrator.confirmation as _cm
    import core.events.bus as _eb
    import core.llm.registry as _pr
    import tools.registry as _tr
    if _cm._confirmation_manager is not None:
        _cm._confirmation_manager = None
    if _eb._event_bus is not None:
        _eb._event_bus = None
    if _pr._provider_registry is not None:
        _pr._provider_registry = None
    _tr._registry = None
    gc.collect()


def create_app() -> FastAPI:
    """Create and configure FastAPI instance."""
    settings = get_settings()

    # Lot 6 — fail-closed on insecure default key in production
    _INSECURE_DEFAULT_KEY = "jarvis-dev-insecure-key-change-me"
    if settings.is_production and settings.api_key == _INSECURE_DEFAULT_KEY:
        raise RuntimeError(
            "JARVIS_API_KEY must be changed from the insecure default before "
            "running in production. Set a strong random secret in your environment."
        )

    # Ensure default tools are registered
    registry = get_tool_registry()
    register_default_tools(registry)

    app = FastAPI(
        title="J.A.R.V.I.S. Node API",
        version="0.7.5",
        description="Distributed modular interface for JARVIS system and node automation.",
        debug=settings.debug,
        lifespan=lifespan,
    )

    # Lot 5 — global exception handler: log full traceback internally, never
    # expose internal paths, IDs or stack traces to clients.
    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        _app_logger.error(
            "Unhandled exception on %s %s: %s\n%s",
            request.method,
            request.url.path,
            exc,
            traceback.format_exc(),
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )

    # Lot 5 -- domain exception handlers
    @app.exception_handler(AuthenticationError)
    async def _authn_handler(request: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(status_code=401, content={"detail": "Authentication required"})

    @app.exception_handler(AuthorizationError)
    async def _authz_handler(request: Request, exc: AuthorizationError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": "Insufficient permissions"})

    @app.exception_handler(IdentityRequiredError)
    async def _identity_handler(request: Request, exc: IdentityRequiredError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": "Identity context required"})

    @app.exception_handler(ResourceNotFoundError)
    async def _not_found_handler(request: Request, exc: ResourceNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "Resource not found"})

    @app.exception_handler(ResourceConflictError)
    async def _conflict_handler(request: Request, exc: ResourceConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": "Resource conflict"})

    @app.exception_handler(InvalidStateError)
    async def _invalid_state_handler(request: Request, exc: InvalidStateError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "Invalid operation state"})

    @app.exception_handler(ConfigurationError)
    async def _config_handler(request: Request, exc: ConfigurationError) -> JSONResponse:
        _app_logger.error("Configuration error: %s", exc)
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    # Lot 6 -- rate limiting middleware
    app.add_middleware(RateLimitMiddleware)
    # Commercial licensing enforcement (outer to rate limiter, inner to CORS)
    app.add_middleware(LicenseEnforcementMiddleware)

    # CORS configuration — env-aware
    # Production: same-origin only (no CORS headers)
    # Development: configurable via JARVIS_CORS_ORIGINS env var
    if settings.is_production:
        cors_origins = settings.cors_origins
    else:
        cors_origins = settings.cors_origins if settings.cors_origins else ["http://localhost:3000"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Device-Token", "X-Anon-Session-Token"],
    )

    # Register API routers
    app.include_router(health_router)
    app.include_router(system_router)
    app.include_router(tools_router)
    app.include_router(chat_router)
    app.include_router(tasks_router)
    app.include_router(devices_router)
    app.include_router(memory_router)
    app.include_router(conversations_router)
    app.include_router(anon_router)
    app.include_router(confirmations_router)
    app.include_router(internal_router)
    app.include_router(llm_router)
    app.include_router(mcp_router)

    return app
