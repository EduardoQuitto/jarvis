"""Structured logging configuration for JARVIS.

Includes a ``SecretRedactionFilter`` that masks sensitive values
(tokens, keys, passwords, etc.) in log output — even at DEBUG level.
"""

import logging
import re
import sys
from typing import Optional


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

_REDACT_PLACEHOLDER = "[REDACTED]"

# Patterns that must never appear in logs.  Order does not matter.
_SECRET_PATTERNS: list[re.Pattern] = [
    # Authorization / Bearer tokens
    re.compile(
        r"((?:Authorization|Bearer)\s*[:=]?\s*)[^\s,;\"'}{]{8,}",
        re.IGNORECASE,
    ),
    # API keys (common env-var names and inline assignments)
    re.compile(
        r"((?:api[_-]?key|JARVIS_API_KEY|X-Api-Key)\s*[:=]\s*)[^\s,;\"'}{]{8,}",
        re.IGNORECASE,
    ),
    # Device / anon-session tokens in headers
    re.compile(
        r"((?:X-Device-Token|X-Anon-Session-Token)\s*[:=]\s*)[^\s,;\"'}{]{8,}",
        re.IGNORECASE,
    ),
    # Operator token
    re.compile(
        r"((?:operator[_-]?token|JARVIS_OPERATOR_TOKEN)\s*[:=]\s*)[^\s,;\"'}{]{8,}",
        re.IGNORECASE,
    ),
    # Generic password / secret / private_key patterns
    re.compile(
        r"((?:password|passwd|secret|private[_-]?key)\s*[:=]\s*)[^\s,;\"'}{]{4,}",
        re.IGNORECASE,
    ),
    # Token-like strings (base64url ≥ 32 chars preceded by "token")
    re.compile(
        r"(token\s*[:=]\s*)[A-Za-z0-9_\-]{32,}",
        re.IGNORECASE,
    ),
]


class SecretRedactionFilter(logging.Filter):
    """Logging filter that scrubs secrets from ``msg`` and ``args``."""

    @staticmethod
    def _redact(text: str) -> str:
        for pattern in _SECRET_PATTERNS:
            text = pattern.sub(rf"\1{_REDACT_PLACEHOLDER}", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        # Redact the formatted message
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redact(str(v)) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(str(a)) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


# Singleton filter instance
_redaction_filter = SecretRedactionFilter()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def configure_logging(level: Optional[str] = None) -> None:
    """Configure global logging format and handler.

    Settings are imported lazily so lightweight components (e.g. voice
    capture in the isolated ``.venv-voice`` environment) can use
    ``get_logger`` without the project's base dependencies installed.
    """
    from core.config import get_settings

    log_level = level or get_settings().log_level
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)

    log_format = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
    date_format = "%Y-%m-%d %H:%M:%S"

    # Reset root handlers
    root = logging.getLogger()
    root.setLevel(numeric_level)

    # Avoid duplicate handlers
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(numeric_level)
        formatter = logging.Formatter(fmt=log_format, datefmt=date_format)
        handler.setFormatter(formatter)
        handler.addFilter(_redaction_filter)
        root.addHandler(handler)
    else:
        # Ensure the redaction filter is on existing handlers
        for handler in root.handlers:
            if _redaction_filter not in handler.filters:
                handler.addFilter(_redaction_filter)


def get_logger(name: str) -> logging.Logger:
    """Obtain a named logger instance."""
    logger = logging.getLogger(name)
    # Ensure redaction filter is attached
    if _redaction_filter not in logger.filters:
        logger.addFilter(_redaction_filter)
    return logger
