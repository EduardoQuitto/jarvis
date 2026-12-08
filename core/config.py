"""JARVIS System Configuration - Pydantic Settings."""

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.contracts.device import DeviceCapability, DeviceType
from core.contracts.enums import NodeRole


def validate_device_endpoint(endpoint: str) -> str:
    """Validate and normalise a device endpoint URL.

    Raises ``ValueError`` for empty, non-HTTP(S) or malformed URLs.
    Returns the normalised URL (trailing slashes stripped).
    """
    if not endpoint or not endpoint.strip():
        raise ValueError("Device endpoint must not be empty")
    if any(c in endpoint for c in ("\r", "\n", "\x00", "\t", "\x7f")):
        raise ValueError("Device endpoint contains invalid control characters")
    endpoint = endpoint.strip()
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Device endpoint must use http or https scheme, got: {parsed.scheme!r}")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise ValueError("Device endpoint must not contain user credentials")
    if not parsed.hostname:
        raise ValueError("Device endpoint must include a hostname")
    if parsed.port is not None and (parsed.port <= 0 or parsed.port > 65535):
        raise ValueError(f"Device endpoint port out of range: {parsed.port}")
    if parsed.path and parsed.path != "/":
        raise ValueError(f"Device endpoint must not contain a path, got: {parsed.path!r}")
    if parsed.query:
        raise ValueError(f"Device endpoint must not contain query parameters, got: {parsed.query!r}")
    if parsed.fragment:
        raise ValueError(f"Device endpoint must not contain fragments, got: {parsed.fragment!r}")
    port_str = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme}://{parsed.hostname}{port_str}"


def endpoint_host_port(endpoint: str) -> Tuple[str, Optional[int]]:
    """Extract (host, port) from a validated device endpoint URL.

    Returns ``(hostname, port)`` where port may be ``None`` when the URL
    does not specify one explicitly.
    """
    parsed = urlparse(validate_device_endpoint(endpoint))
    return (parsed.hostname or "", parsed.port)


class TrustedDeviceConfig(BaseModel):
    """SERVER-side descriptor for a provisioned device.

    Fields come from the SERVER configuration (env / JSON), never from the
    client. ``token`` is a SecretStr so it is never printed or serialised in
    logs/exceptions.
    """

    token: SecretStr = Field(default=SecretStr(""), description="Per-device secret token")
    owner_id: Optional[str] = Field(default=None, description="Owner bound to this device")
    endpoint: str = Field(default="", description="HTTP(S) base URL of the device")
    device_type: DeviceType = Field(default=DeviceType.UNKNOWN, description="Device role in topology")
    capabilities: List[DeviceCapability] = Field(default_factory=list, description="Capabilities this device exposes")

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint(cls, v: str) -> str:
        if not v:
            return v
        return validate_device_endpoint(v)

    @field_validator("owner_id")
    @classmethod
    def _validate_owner_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_stripped = v.strip()
        if not v_stripped:
            raise ValueError("owner_id cannot be empty")
        if len(v_stripped) > 128:
            raise ValueError("owner_id exceeds maximum length of 128 characters")
        if not re.match(r"^[a-z0-9_-]+$", v_stripped):
            raise ValueError(f"owner_id contains invalid characters: {v_stripped!r}")
        return v_stripped


# ---------------------------------------------------------------------------
# Singleton management
# ---------------------------------------------------------------------------

# Public alias used by tests via monkeypatch.setattr(config_module, "_settings", ...)
_settings: Optional["Settings"] = None
# Internal alias kept for backward compat (points to same slot)
_settings_instance: Optional["Settings"] = None


def get_settings() -> "Settings":
    """Return the global Settings singleton (created on first call)."""
    global _settings, _settings_instance
    if _settings is not None:
        return _settings
    if _settings_instance is None:
        _settings_instance = Settings()
    return _settings_instance


def reset_settings() -> None:
    """Discard the cached singleton so the next ``get_settings()`` re-reads env.

    Used exclusively by tests to isolate environment between runs.
    """
    global _settings, _settings_instance
    _settings = None
    _settings_instance = None


# ---------------------------------------------------------------------------
# Main Settings class
# ---------------------------------------------------------------------------

class Settings(BaseSettings):
    """JARVIS System Settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Node Identity & Topology
    node_id: str = Field(default="node2-dev", description="Unique identifier of this node instance")
    node_role: NodeRole = Field(default=NodeRole.NODE2, description="Node role in the JARVIS topology")
    env: str = Field(default="development", description="Environment: development, test, production")
    debug: bool = Field(default=True, description="Enable debug logging and behavior")

    # Network & API
    host: str = Field(default="127.0.0.1", description="Host address to bind HTTP/WS server")
    port: int = Field(default=8000, description="Port to bind HTTP/WS server")
    api_key: str = Field(
        default="jarvis-dev-insecure-key-change-me",
        description="Shared API key for node authentication",
    )

    # Database
    db_path: str = Field(default="data/jarvis.db", description="SQLite database path")

    # Remote bridge (CORE -> SERVER)
    server_url: str = Field(default="", description="SERVER base URL for central state")
    server_api_key: str = Field(default="", description="API key for authenticating with the SERVER")
    server_timeout: float = Field(default=30.0, description="HTTP timeout for server requests (seconds)")
    server_heartbeat_interval: float = Field(default=30.0, description="Seconds between server heartbeat pings")
    device_token: str = Field(default="", description="Per-device token sent as X-Device-Token")

    # Central state
    central_state_enabled: bool = Field(
        default=False,
        description="Route persistence through the SERVER central state",
    )
    central_state_required: bool = Field(
        default=False,
        description="Fail-closed when central state is unavailable",
    )

    # Operator / admin
    operator_token: Optional[SecretStr] = Field(
        default=None,
        description="Operator credential for administrative actions",
    )

    # Commercial Licensing
    license_key: str = Field(
        default="",
        description="Signed commercial JWT license key (JARVIS_LICENSE_KEY)",
    )
    license_file: str = Field(
        default="license.key",
        description="Path to license key file used if JARVIS_LICENSE_KEY is empty",
    )
    license_grace_days: int = Field(
        default=7,
        ge=0,
        le=90,
        description="Grace period in days after license expiration or network failure",
    )
    license_server_url: str = Field(
        default="",
        description="Optional online license verification endpoint (empty = offline-first)",
    )

    # Security & Allowlist
    allowlist_enabled: bool = Field(default=True, description="Enforce execution allowlists")
    allowed_apps: Dict[str, str] = Field(
        default_factory=lambda: {
            "notepad": "notepad.exe",
            "calc": "calc.exe",
            "cmd": "cmd.exe",
        },
        description="Allowed application aliases to executables",
    )
    allowed_paths: List[str] = Field(
        default_factory=lambda: [
            str(Path.home()),
            os.path.abspath("."),
        ],
        description="Allowed directory paths for file operations",
    )

    # LLM
    llm_provider: str = Field(default="mock", description="Default LLM provider")
    llm_model: str = Field(default="mock-model", description="Default LLM model name")
    llm_api_key: str = Field(default="", description="Default LLM provider API key")
    llm_base_url: str = Field(default="", description="Base URL for local/custom LLM server")
    llm_timeout: float = Field(default=120.0, description="HTTP timeout for LLM requests (seconds)")

    google_api_key: str = Field(default="", description="Google Gemini / PaLM API key")
    google_model: str = Field(default="gemini-3.7-flash", description="Google Gemini model name")
    google_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta/openai/",
        description="Google AI Studio OpenAI-compatible base URL",
    )

    external_llm_provider: Optional[str] = Field(default=None, description="External fallback LLM provider")
    external_llm_model: Optional[str] = Field(default=None, description="External fallback LLM model")
    external_llm_api_key: Optional[str] = Field(default=None, description="External fallback API key")
    external_llm_base_url: Optional[str] = Field(default=None, description="External fallback base URL")

    # Context & Tool selection
    context_budget_enabled: bool = Field(default=True, description="Enable sliding context window budget")
    tool_selection_enabled: bool = Field(default=True, description="Enable dynamic tool filtering")
    tool_selection_min_tools: int = Field(default=3, description="Minimum tools selected by filter")
    tool_selection_max_tools: int = Field(default=10, description="Maximum tools selected by filter")

    # Confirmation
    confirm_yellow_actions: bool = Field(default=True, description="Require confirmation for YELLOW actions")
    confirm_red_actions: bool = Field(default=True, description="Require explicit confirmation for RED actions")

    # Webhooks & Home Assistant
    notification_webhook_url: Optional[str] = Field(default=None, description="Webhook URL for external notifications")
    home_assistant_enabled: bool = Field(default=False, description="Enable Home Assistant integration")
    home_assistant_url: str = Field(default="", description="Home Assistant instance base URL")
    home_assistant_token: str = Field(default="", description="Home Assistant Long-Lived Access Token")
    home_assistant_timeout: float = Field(default=10.0, description="Home Assistant API timeout (seconds)")

    # Logging
    log_level: str = Field(default="INFO", description="Python logging level name")

    # CORS
    cors_origins: List[str] = Field(
        default_factory=list,
        description="Allowed CORS origins (empty = use default dev origins)",
    )

    # Networking / presence
    heartbeat_interval: int = Field(default=30, description="Seconds between heartbeat pings")
    advertise_ip: str = Field(default="", description="IP to advertise to the SERVER for registration")
    advertise_port: int = Field(default=0, description="Port to advertise to the SERVER")
    node_advertise_ip: str = Field(default="", description="Alias for advertise_ip")
    node_advertise_port: int = Field(default=0, description="Alias for advertise_port")
    net_allow_private_networks: List[str] = Field(
        default_factory=list,
        description="CIDR ranges allowed for fetch_url (SSRF guard). Default: all private/blocked.",
    )

    # Trusted devices (SERVER-side provisioned descriptors)
    trusted_devices: Dict[str, TrustedDeviceConfig] = Field(
        default_factory=dict,
        description="Map of device_id -> TrustedDeviceConfig",
    )

    @field_validator("server_heartbeat_interval")
    @classmethod
    def _validate_server_heartbeat_interval(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0.01 or v > 86400.0:
            raise ValueError(
                "server_heartbeat_interval must be a finite number between 0.01 and 86400.0 seconds"
            )
        return float(v)

    @field_validator("trusted_devices", mode="before")
    @classmethod
    def _parse_trusted_devices(cls, v: Any) -> Any:
        if isinstance(v, str):
            try:
                data = json.loads(v)
            except Exception as e:
                raise ValueError(f"Invalid JSON for trusted_devices: {e}") from e
            if isinstance(data, dict):
                return {
                    k: TrustedDeviceConfig(**item) if isinstance(item, dict) else item
                    for k, item in data.items()
                }
            return data
        return v

    @model_validator(mode="after")
    def _validate_unique_tokens(self) -> "Settings":
        tokens = set()
        for device_id, desc in self.trusted_devices.items():
            tok = desc.token.get_secret_value() if hasattr(desc.token, "get_secret_value") else str(desc.token)
            if tok:
                if tok in tokens:
                    raise ValueError(f"Duplicate device token detected across devices: {device_id}")
                tokens.add(tok)
        # Lot 6 — refuse to run in production with the insecure default API key,
        # debug=True, or wildcard CORS origins.
        _INSECURE_DEFAULT = "jarvis-dev-insecure-key-change-me"
        if self.env == "production":
            if self.api_key == _INSECURE_DEFAULT:
                raise ValueError(
                    "JARVIS_API_KEY must be changed from the insecure default before "
                    "running in production. Set a strong random secret in JARVIS_API_KEY."
                )
            if self.debug:
                raise ValueError(
                    "JARVIS_DEBUG must be false when JARVIS_ENV=production."
                )
            if "*" in self.cors_origins:
                raise ValueError(
                    "Wildcard '*' in JARVIS_CORS_ORIGINS is forbidden in production."
                )
        return self

    # Security properties
    @property
    def is_production(self) -> bool:
        """Helper to determine if running in production mode."""
        return self.env == "production"
