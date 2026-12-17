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
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: Signatures older or newer than this many seconds are rejected (replay window).
WEBHOOK_TOLERANCE_SECONDS = 300

_SIGNATURE_RE = re.compile(r"[0-9a-fA-F]{64}")
_TIMESTAMP_RE = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True)
class VerifiedWebhook:
    """Result of :func:`verify_webhook`. When ``ok`` is false, ``reason`` says why."""

    ok: bool
    reason: str = ""
    #: Event name, from the signed body.
    event: str = ""
    #: The x-liddie-delivery-id header. It is NOT covered by the signature.
    delivery_id: str = ""
    #: Deduplication key built only from signed fields (paymentId, event, amountPaid).
    #: Dedupe on this: a replay with a rewritten delivery-id header cannot change it.
    dedupe_key: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


def _header(headers: Mapping[str, Any], name: str) -> str | None:
    """Case-insensitive header lookup over dicts and framework header objects.

    The first value of a repeated header wins (Werkzeug, Starlette and Django return
    the first; list-valued bags such as Symfony's are handled too).
    """
    if not hasattr(headers, "items"):
        return None
    value = headers.get(name) if hasattr(headers, "get") else None
    if value is None:
        lowered = name.lower()
        value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == lowered), None)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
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
    except (UnicodeDecodeError, ValueError, RecursionError):
        return VerifiedWebhook(False, "body is not JSON")
    if not isinstance(payload, dict):
        return VerifiedWebhook(False, "body is not a JSON object")

    # Only the body is signed: the event and the identifiers come from it. An event
    # header that disagrees with the signed body means the request was tampered with.
    event = payload.get("event")
    payment_id = payload.get("paymentId")
    if not isinstance(event, str) or not event or not isinstance(payment_id, str) or not payment_id:
        return VerifiedWebhook(False, "body lacks event or paymentId")
    event_header = _header(headers, "x-liddie-event")
    if event_header is not None and event_header != event:
        return VerifiedWebhook(False, "event header does not match the signed body")

    return VerifiedWebhook(
        True,
        event=event,
        delivery_id=_header(headers, "x-liddie-delivery-id") or "",
        dedupe_key=f"{payment_id}:{event}:{json.dumps(payload.get('amountPaid'))}",
        payload=payload,
    )
