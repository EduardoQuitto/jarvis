"""Canonical integrity helpers for confirmation action records."""

import hashlib
import json
from decimal import Decimal
from typing import Any, Dict, List


def _json_default(value: Any) -> Dict[str, str]:
    if isinstance(value, Decimal):
        return {"__jarvis_type__": "decimal", "value": str(value)}
    raise TypeError(f"Unsupported confirmation value: {type(value).__name__}")


def confirmation_fingerprint(
    confirmation_id: str,
    session_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    security_level: str,
    call_id: str,
    remaining_calls: List[Dict[str, Any]],
) -> str:
    payload = {
        "confirmation_id": confirmation_id,
        "session_id": session_id or "",
        "tool_name": tool_name,
        "arguments": arguments,
        "security_level": security_level,
        "call_id": call_id or "",
        "remaining_calls": remaining_calls or [],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=_json_default,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
