"""Native OS Keyring & Device Provisioning helpers for JARVIS (Phase 1B).

Provides:
  1. ``SecretBackend`` abstraction for OS-native credential storage:
       - Python ``keyring`` library (when installed)
       - Windows Credential Manager via ``ctypes`` (``advapi32.dll``)
       - Linux Secret Service via ``secret-tool`` (``libsecret``)
       - In-memory mock restricted to tests (``JARVIS_KEYRING_MOCK=true``)
     Fail-closed: never falls back to plaintext files.  Raises
     ``KeyringUnavailableError`` when no secure backend is available.

  2. ``KeyringManager`` for device token provisioning, BLAKE2b hashing,
     constant-time verification, rotation, and revocation.
"""

import abc
import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple

from core.exceptions import ConfigurationError


class KeyringUnavailableError(ConfigurationError):
    """Raised when a native keyring backend is required but unavailable."""


# ---------------------------------------------------------------------------
# OS Keyring abstraction
# ---------------------------------------------------------------------------

_SERVICE_NAME = "jarvis-ai"


class SecretBackend(abc.ABC):
    """Abstract interface for secure credential storage."""

    @abc.abstractmethod
    def set_secret(self, name: str, value: str) -> None: ...

    @abc.abstractmethod
    def get_secret(self, name: str) -> Optional[str]: ...

    @abc.abstractmethod
    def delete_secret(self, name: str) -> bool: ...


class PythonKeyringBackend(SecretBackend):
    """Delegates to the ``keyring`` third-party package if installed."""

    def __init__(self, service: str = _SERVICE_NAME) -> None:
        import keyring  # type: ignore[import-untyped]
        self._kr = keyring
        self._service = service

    def set_secret(self, name: str, value: str) -> None:
        self._kr.set_password(self._service, name, value)

    def get_secret(self, name: str) -> Optional[str]:
        return self._kr.get_password(self._service, name)

    def delete_secret(self, name: str) -> bool:
        try:
            self._kr.delete_password(self._service, name)
            return True
        except Exception:
            return False


class SecretToolBackend(SecretBackend):
    """Linux Secret Service backend using ``secret-tool`` CLI (libsecret)."""

    def __init__(self, service: str = _SERVICE_NAME) -> None:
        self._service = service

    def set_secret(self, name: str, value: str) -> None:
        proc = subprocess.run(
            ["secret-tool", "store", "--label", f"JARVIS {name}", "service", self._service, "account", name],
            input=value.encode("utf-8"),
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise KeyringUnavailableError("secret-tool store failed")

    def get_secret(self, name: str) -> Optional[str]:
        proc = subprocess.run(
            ["secret-tool", "lookup", "service", self._service, "account", name],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            return None
        val = proc.stdout.decode("utf-8").rstrip("\r\n")
        return val or None

    def delete_secret(self, name: str) -> bool:
        proc = subprocess.run(
            ["secret-tool", "clear", "service", self._service, "account", name],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0


class WindowsCredManBackend(SecretBackend):
    """Windows Credential Manager backend via ``advapi32.dll``."""

    def __init__(self, service: str = _SERVICE_NAME) -> None:
        if sys.platform != "win32":
            raise KeyringUnavailableError("Windows Credential Manager only available on win32")
        self._service = service

    def _target(self, name: str) -> str:
        return f"{self._service}:{name}"

    def set_secret(self, name: str, value: str) -> None:
        import ctypes
        from ctypes import wintypes

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        blob = value.encode("utf-16-le")
        blob_buf = (ctypes.c_ubyte * len(blob))(*blob)
        cred = CREDENTIALW()
        cred.Type = 1  # CRED_TYPE_GENERIC
        cred.TargetName = self._target(name)
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = blob_buf
        cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = name

        advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
        if not advapi32.CredWriteW(ctypes.byref(cred), 0):
            raise KeyringUnavailableError("CredWriteW failed")

    def get_secret(self, name: str) -> Optional[str]:
        import ctypes
        from ctypes import wintypes

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
        pcred = ctypes.POINTER(CREDENTIALW)()
        if not advapi32.CredReadW(self._target(name), 1, 0, ctypes.byref(pcred)):
            return None
        try:
            size = pcred.contents.CredentialBlobSize
            raw = bytes(pcred.contents.CredentialBlob[:size])
            return raw.decode("utf-16-le")
        finally:
            advapi32.CredFree(pcred)

    def delete_secret(self, name: str) -> bool:
        import ctypes
        advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
        return bool(advapi32.CredDeleteW(self._target(name), 1, 0))


class MemoryKeyringBackend(SecretBackend):
    """In-memory mock backend — ONLY for unit tests."""

    def __init__(self) -> None:
        self._secrets: Dict[str, str] = {}

    def set_secret(self, name: str, value: str) -> None:
        if not name:
            raise ValueError("Secret name must not be empty")
        self._secrets[name] = value

    def get_secret(self, name: str) -> Optional[str]:
        return self._secrets.get(name)

    def delete_secret(self, name: str) -> bool:
        return self._secrets.pop(name, None) is not None


def get_secret_backend() -> SecretBackend:
    """Resolve the OS-native keyring backend, or mock when explicitly enabled for tests.

    Never falls back to plaintext files.  Raises ``KeyringUnavailableError``
    when no secure backend is available and ``JARVIS_KEYRING_MOCK`` is not ``true``.
    """
    if os.environ.get("JARVIS_KEYRING_MOCK", "").lower() == "true":
        return MemoryKeyringBackend()

    # 1. Third-party keyring library if installed and functional
    try:
        import keyring  # type: ignore[import-untyped]
        backend = keyring.get_keyring()
        if "fail" not in type(backend).__name__.lower():
            return PythonKeyringBackend()
    except Exception:
        pass

    # 2. Native Windows Credential Manager
    if sys.platform == "win32":
        return WindowsCredManBackend()

    # 3. Linux Secret Service via secret-tool (only if DBUS session is active)
    if shutil.which("secret-tool") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return SecretToolBackend()

    raise KeyringUnavailableError(
        "No native OS keyring backend is available (install 'keyring' or "
        "enable Secret Service / Windows Credential Manager). Plaintext fallback is forbidden."
    )


# ---------------------------------------------------------------------------
# Token generation & verification
# ---------------------------------------------------------------------------

def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe cryptographically secure random token."""
    return secrets.token_urlsafe(nbytes)


def hash_token(raw_token: str) -> str:
    """Return a BLAKE2b hex-digest of *raw_token*."""
    if not raw_token:
        raise ValueError("Token must not be empty")
    return hashlib.blake2b(raw_token.encode("utf-8"), digest_size=32).hexdigest()


def verify_token(raw_token: str, stored_hash: str) -> bool:
    """Constant-time comparison of *raw_token* against *stored_hash*."""
    if not raw_token or not stored_hash:
        return False
    candidate_hash = hash_token(raw_token)
    return hmac.compare_digest(candidate_hash, stored_hash)


# ---------------------------------------------------------------------------
# Provisioning record & KeyringManager
# ---------------------------------------------------------------------------

class ProvisioningRecord:
    """Snapshot of a device provisioning event."""

    __slots__ = ("device_id", "owner_id", "token_hash", "issued_at", "revoked_at")

    def __init__(
        self,
        device_id: str,
        owner_id: Optional[str],
        token_hash: str,
        issued_at: Optional[datetime] = None,
        revoked_at: Optional[datetime] = None,
    ) -> None:
        self.device_id = device_id
        self.owner_id = owner_id
        self.token_hash = token_hash
        self.issued_at = issued_at or datetime.now(timezone.utc)
        self.revoked_at = revoked_at

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


class KeyringManager:
    """Manages device token provisioning, rotation, revocation, and secret storage."""

    def __init__(self, backend: Optional[SecretBackend] = None) -> None:
        self._store: dict[str, list[ProvisioningRecord]] = {}
        self._backend = backend

    def _get_backend(self) -> SecretBackend:
        if self._backend is None:
            self._backend = get_secret_backend()
        return self._backend

    def set_secret(self, name: str, value: str) -> None:
        self._get_backend().set_secret(name, value)

    def get_secret(self, name: str) -> Optional[str]:
        return self._get_backend().get_secret(name)

    def delete_secret(self, name: str) -> bool:
        return self._get_backend().delete_secret(name)

    def provision(
        self,
        device_id: str,
        owner_id: Optional[str] = None,
    ) -> Tuple[str, ProvisioningRecord]:
        """Issue a new device token and record the provisioning event."""
        if not device_id or not device_id.strip():
            raise ValueError("device_id must not be empty")

        raw_token = generate_token()
        token_hash = hash_token(raw_token)
        record = ProvisioningRecord(device_id=device_id, owner_id=owner_id, token_hash=token_hash)
        self._store.setdefault(device_id, []).append(record)
        return raw_token, record

    def rotate(
        self,
        device_id: str,
        owner_id: Optional[str] = None,
    ) -> Tuple[str, ProvisioningRecord]:
        """Revoke all active tokens for *device_id* and issue a fresh one."""
        now = datetime.now(timezone.utc)
        for record in self._store.get(device_id, []):
            if record.revoked_at is None:
                record.revoked_at = now
        return self.provision(device_id, owner_id=owner_id)

    def revoke(self, device_id: str) -> int:
        """Revoke all active tokens for *device_id*."""
        now = datetime.now(timezone.utc)
        count = 0
        for record in self._store.get(device_id, []):
            if record.revoked_at is None:
                record.revoked_at = now
                count += 1
        return count

    def verify(self, device_id: str, raw_token: str) -> bool:
        """Return True when *raw_token* matches an active token for *device_id*."""
        for record in self._store.get(device_id, []):
            if record.is_active and verify_token(raw_token, record.token_hash):
                return True
        return False

    def get_active_records(self, device_id: str) -> list[ProvisioningRecord]:
        """Return all non-revoked provisioning records for *device_id*."""
        return [r for r in self._store.get(device_id, []) if r.is_active]


_keyring: Optional[KeyringManager] = None


def get_keyring() -> KeyringManager:
    """Return the global KeyringManager singleton."""
    global _keyring
    if _keyring is None:
        _keyring = KeyringManager()
    return _keyring
