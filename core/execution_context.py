"""Trusted execution context — propagated through the orchestrator and tools.

Carries the authenticated identity (device + owner) so every layer can
enforce isolation without re-doing authentication.

This is the **single canonical definition**.  All modules must import from
here.  The class is frozen (immutable) so it cannot be tampered with after
creation by the SERVER authentication layer.
"""

from dataclasses import dataclass
from typing import Optional

from core.config import TrustedDeviceConfig
from core.exceptions import IdentityRequiredError


@dataclass(frozen=True)
class TrustedExecutionContext:
    """Immutable execution context created by the SERVER authentication layer.

    Fields:
        device_id:  Authenticated device identifier (from SERVER registry).
        descriptor: Full SERVER-side device descriptor (type, capabilities, endpoint).
        owner_id:   Owner bound to the device (may be ``None`` for anon sessions).
        is_operator: Whether this context carries operator-level authority.
        anon_session_id: Anonymous session identifier when applicable.
    """

    device_id: str
    descriptor: TrustedDeviceConfig
    owner_id: Optional[str] = None
    is_operator: bool = False
    anon_session_id: Optional[str] = None

    # -- convenience properties ------------------------------------------

    @property
    def has_owner(self) -> bool:
        """True when a non-empty owner_id is present."""
        return bool(self.owner_id)

    @property
    def has_device(self) -> bool:
        """True when a non-empty device_id is present."""
        return bool(self.device_id)

    # -- enforcement methods ---------------------------------------------

    def require_owner_id(self) -> str:
        """Return owner_id or raise ``IdentityRequiredError``.

        Call this whenever an operation MUST have an owner to proceed.
        """
        if not self.owner_id:
            raise IdentityRequiredError(
                "Operation requires a trusted owner_id but none is present in "
                "the execution context."
            )
        return self.owner_id

    def require_device_id(self) -> str:
        """Return device_id or raise ``IdentityRequiredError``.

        Call this whenever an operation MUST have a device identifier.
        """
        if not self.device_id:
            raise IdentityRequiredError(
                "Operation requires a trusted device_id but none is present in "
                "the execution context."
            )
        return self.device_id
