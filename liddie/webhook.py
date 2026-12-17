"""Webhook signature verification.

Liddie signs ``HMAC-SHA256(secret, "<timestamp>.<rawBody>")`` (hex) and sends it in
``x-liddie-sig``, with the Unix-seconds timestamp in ``x-liddie-timestamp``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

#: Signatures older or newer than this many seconds are rejected (replay window).
WEBHOOK_TOLERANCE_SECONDS = 300

_SIGNATURE_RE = re.compile(r"[0-9a-fA-F]{64}")
_TIMESTAMP_RE = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True)
class VerifiedWebhook:
    """Result of :func:`verify_webhook`. When ``ok`` is false, ``reason`` says why."""

    ok: bool
    reason: str = ""
    event: str = ""
    delivery_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup that works with plain dicts and framework objects."""
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == lowered), None)
    return value if isinstance(value, str) else None


def verify_webhook(
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
    *,
    now: int | None = None,
) -> VerifiedWebhook:
    """Verify a Liddie webhook.

    Args:
        raw_body: The exact bytes received. Never a re-serialized JSON.
        headers: Request headers (any case).
        secret: Your webhook signing secret (64 hex, shown once in the dashboard).
        now: Override the clock, in Unix seconds (tests).
    """
    if not isinstance(secret, str) or not secret:
        return VerifiedWebhook(False, "missing secret")
    if not isinstance(raw_body, (bytes, bytearray)):
        return VerifiedWebhook(False, "raw body required")

    timestamp = _header(headers, "x-liddie-timestamp")
    signature = _header(headers, "x-liddie-sig")
    if timestamp is None or not _TIMESTAMP_RE.fullmatch(timestamp):
        return VerifiedWebhook(False, "missing or invalid timestamp")
    current = int(time.time()) if now is None else now
    if abs(current - int(timestamp)) > WEBHOOK_TOLERANCE_SECONDS:
        return VerifiedWebhook(False, "timestamp outside tolerance")
    if signature is None or not _SIGNATURE_RE.fullmatch(signature):
        return VerifiedWebhook(False, "missing or malformed signature")

    expected = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + bytes(raw_body), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, bytes.fromhex(signature)):
        return VerifiedWebhook(False, "signature mismatch")

    try:
        payload = json.loads(bytes(raw_body).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return VerifiedWebhook(False, "body is not JSON")
    if not isinstance(payload, dict):
        return VerifiedWebhook(False, "body is not a JSON object")

    return VerifiedWebhook(
        True,
        event=_header(headers, "x-liddie-event") or str(payload.get("event", "")),
        delivery_id=_header(headers, "x-liddie-delivery-id") or "",
        payload=payload,
    )
