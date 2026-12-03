"""Domain exception hierarchy for JARVIS.

All domain-specific exceptions inherit from ``JarvisError``.  Security
and identity exceptions form a separate branch so callers can catch them
at the appropriate granularity.

These exceptions are **never** surfaced to HTTP clients verbatim.  The
global exception handler in ``server/app.py`` maps them to safe,
generic HTTP responses.
"""


class JarvisError(Exception):
    """Base exception for all JARVIS domain errors."""


# ---------------------------------------------------------------------------
# Security / Identity
# ---------------------------------------------------------------------------

class JarvisSecurityError(JarvisError):
    """Base for all security-related errors (authn, authz, identity)."""


class AuthenticationError(JarvisSecurityError):
    """Caller could not be authenticated (missing or invalid credentials)."""


class AuthorizationError(JarvisSecurityError):
    """Caller is authenticated but lacks the required authority."""


class IdentityRequiredError(JarvisSecurityError):
    """A trusted identity field (owner_id, device_id, …) is required but absent."""


class ContextForgeryError(JarvisSecurityError):
    """An untrusted source attempted to supply or override execution context."""


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

class ResourceNotFoundError(JarvisError):
    """Requested resource does not exist."""


class ResourceConflictError(JarvisError):
    """Operation conflicts with the current state of the resource."""


class InvalidStateError(JarvisError):
    """Operation cannot proceed because a precondition is not met."""


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------

class IntegrationError(JarvisError):
    """Communication with an external service or subsystem failed."""


class ConfigurationError(JarvisError):
    """Missing or invalid configuration detected at startup or runtime."""
