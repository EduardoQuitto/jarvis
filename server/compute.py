"""Compute-plane helpers for the SERVER gateway (Phase 12).

- select_compute_node(): pick one ONLINE/READY CORE with LLM capability
  from the DeviceRegistry. V1 semantics: first match wins; the code is
  structured so smarter selection can replace it later (no balancing now).
- forward_chat_send / forward_chat_stream(): forward an authenticated chat
  request to the selected CORE internal endpoint and return/relay the result.

No queue, no scheduler, no workers. Timeouts reuse the LLM budget.
"""

import asyncio
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from core.config import TrustedDeviceConfig, get_settings, validate_device_endpoint
from core.contracts.device import Device, DeviceCapability, DeviceType, NodeStatus
from core.device.registry import DeviceRegistry
from core.logger import get_logger

logger = get_logger("jarvis.server.compute")

# Timeout for compute node selection to prevent indefinite hangs
COMPUTE_NODE_SELECTION_TIMEOUT = 5.0


class ComputeUnavailable(Exception):
    """Explicit error: no usable compute CORE (never a faked response)."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


_registry: Optional[DeviceRegistry] = None


def _get_registry() -> DeviceRegistry:
    global _registry
    if _registry is None:
        _registry = DeviceRegistry()
    return _registry


def reset_compute_registry() -> None:
    """Reset the gateway registry cache (used by tests)."""
    global _registry
    _registry = None


def _capability_values(device: Device) -> List[str]:
    values = []
    for capability in device.capabilities or []:
        values.append(capability.value if hasattr(capability, "value") else str(capability))
    return values


def _trusted_descriptor(device_id: str) -> Optional[TrustedDeviceConfig]:
    """Return the SERVER-side descriptor for a provisioned device."""
    return get_settings().trusted_devices.get(device_id)


def _trusted_compute_endpoint(device_id: str) -> Optional[str]:
    """Return the trusted endpoint only for a provisioned LLM CORE."""
    descriptor = _trusted_descriptor(device_id)
    if descriptor is None:
        return None
    if descriptor.device_type != DeviceType.CORE:
        return None
    if DeviceCapability.LLM not in descriptor.capabilities:
        return None
    try:
        return validate_device_endpoint(descriptor.endpoint)
    except ValueError:
        logger.error("Invalid trusted endpoint for device: %s", device_id)
        return None


def is_compute_eligible(device: Device) -> bool:
    """A CORE is eligible only when online and provisioned as an LLM CORE.

    SQLite proves liveness only. Device type, capabilities and the compute
    endpoint come from the SERVER-side trusted descriptor.
    """
    if device.device_type != DeviceType.CORE:
        return False
    if device.status not in (NodeStatus.ONLINE, NodeStatus.READY):
        return False
    if DeviceCapability.LLM.value not in _capability_values(device):
        return False
    return _trusted_compute_endpoint(device.device_id) is not None


async def select_compute_node() -> Optional[Device]:
    """Return one eligible provisioned compute CORE, or None."""
    registry = _get_registry()
    try:
        online = await registry.get_online_devices()
    except Exception as e:
        logger.error("Compute discovery failed: %s", str(e))
        return None
    eligible = [d for d in online if is_compute_eligible(d)]
    if not eligible:
        return None
    node = eligible[0]
    endpoint = _trusted_compute_endpoint(node.device_id)
    logger.info("Selected compute node: %s (%s)", node.device_id, endpoint)
    return node


def compute_base_url(device: Device) -> str:
    """Trusted HTTP origin for a provisioned compute node (no secrets)."""
    endpoint = _trusted_compute_endpoint(device.device_id)
    if endpoint is None:
        raise ComputeUnavailable(
            "No trusted compute endpoint is configured for this device."
        )
    return endpoint


def _forward_headers() -> Dict[str, str]:
    settings = get_settings()
    headers = {"Content-Type": "application/json"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    return headers


def _forward_timeout() -> float:
    return get_settings().llm_timeout


async def forward_chat_send(
    payload: Dict[str, Any], node: Optional[Device] = None,
) -> Dict[str, Any]:
    """Forward POST /api/chat/send to the selected CORE. Raises on failure."""
    # Overall gateway timeout to prevent indefinite hangs (shorter than LLM timeout)
    GATEWAY_TIMEOUT = 10.0
    # Use shorter HTTP timeout for gateway to ensure fast failover
    GATEWAY_HTTP_TIMEOUT = 10.0
    
    async def _do_forward() -> Dict[str, Any]:
        # Resolve compute node with timeout
        try:
            resolved_node = await asyncio.wait_for(
                select_compute_node(), timeout=COMPUTE_NODE_SELECTION_TIMEOUT
            )
        except asyncio.TimeoutError:
            raise ComputeUnavailable(
                "Compute node selection timed out; no eligible CORE available."
            )
        
        if resolved_node is None:
            raise ComputeUnavailable("No eligible compute CORE is online.")
        
        url = f"{compute_base_url(resolved_node)}/internal/chat/send"
        # The payload should already contain owner_id from the request
        try:
            async with httpx.AsyncClient(timeout=GATEWAY_HTTP_TIMEOUT) as client:
                response = await client.post(url, headers=_forward_headers(), json=payload)
        except httpx.TimeoutException as e:
            raise ComputeUnavailable(f"Compute node timed out: {e}") from e
        except (httpx.ConnectError, httpx.NetworkError) as e:
            raise ComputeUnavailable(f"Compute node unreachable: {e}") from e
        if response.status_code >= 400:
            raise ComputeUnavailable(
                f"Compute node returned HTTP {response.status_code}.",
                status_code=response.status_code,
            )
        try:
            return response.json()
        except Exception as e:
            raise ComputeUnavailable(f"Compute node returned invalid JSON: {e}") from e
        
    try:
        return await asyncio.wait_for(_do_forward(), timeout=GATEWAY_TIMEOUT)
    except asyncio.TimeoutError:
        raise ComputeUnavailable("Gateway operation timed out; no eligible CORE available.")


async def forward_chat_stream(
    payload: Dict[str, Any], node: Optional[Device] = None,
) -> AsyncGenerator[bytes, None]:
    """Forward POST /internal/chat/stream, relaying raw SSE bytes untouched.

    The generator owns the upstream connection: breaking out closes it via
    aclose, so client disconnects leave no orphan upstream connection.
    Raises ComputeUnavailable before the first byte when no CORE is online;
    mid-stream transport failures propagate to the caller.

    Uses asyncio.timeout() (Python 3.11+) for a wall-clock cap on the
    entire stream, since asyncio.wait_for() is not compatible with async
    generators.
    """
    # Overall gateway timeout — applied via asyncio.timeout() on the entire
    # streaming block. asyncio.wait_for() cannot wrap an async generator.
    GATEWAY_TIMEOUT = 10.0
    # Per-request HTTP client timeout for the upstream CORE connection.
    GATEWAY_HTTP_TIMEOUT = 10.0

    try:
        # Resolve compute node first (with its own timeout).
        try:
            resolved_node = await asyncio.wait_for(
                select_compute_node(), timeout=COMPUTE_NODE_SELECTION_TIMEOUT
            )
        except asyncio.TimeoutError:
            raise ComputeUnavailable(
                "Compute node selection timed out; no eligible CORE available."
            )

        if resolved_node is None:
            raise ComputeUnavailable("No eligible compute CORE is online.")

        url = f"{compute_base_url(resolved_node)}/internal/chat/stream"

        # asyncio.timeout() is compatible with async generators (Python 3.11+).
        try:
            async with asyncio.timeout(GATEWAY_TIMEOUT):
                async with httpx.AsyncClient(timeout=GATEWAY_HTTP_TIMEOUT) as client:
                    async with client.stream(
                        "POST", url, headers=_forward_headers(), json=payload
                    ) as response:
                        if response.status_code >= 400:
                            raise ComputeUnavailable(
                                f"Compute node returned HTTP {response.status_code}.",
                                status_code=response.status_code,
                            )
                        async for chunk in response.aiter_bytes():
                            yield chunk
        except asyncio.TimeoutError:
            raise ComputeUnavailable(
                "Gateway stream timed out; compute CORE did not respond in time."
            )
    except ComputeUnavailable:
        raise
    except httpx.TimeoutException as e:
        raise ComputeUnavailable(f"Compute node stream timed out: {e}") from e
    except (httpx.ConnectError, httpx.NetworkError) as e:
        raise ComputeUnavailable(f"Compute node stream unreachable: {e}") from e
