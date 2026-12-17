"""Minimal, dependency-free client for the Liddie merchant API.

Security choices:
- The API key is only ever sent to the fixed Liddie origin of the chosen environment.
- Redirects are refused, so the Authorization header can never be forwarded elsewhere.
- Every request has a timeout.
- The key is never included in errors or logs.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Literal, Mapping

from .errors import LiddieError

Environment = Literal["sandbox", "production"]


@dataclass(frozen=True)
class _EnvironmentConfig:
    api_base: str
    checkout_base: str
    key_prefix: str


ENVIRONMENTS: Mapping[str, _EnvironmentConfig] = {
    "sandbox": _EnvironmentConfig("https://sandbox.liddie.io", "https://sandbox.liddie.io", "lid_test_"),
    "production": _EnvironmentConfig("https://api.liddie.io", "https://dash.liddie.io", "lid_live_"),
}

#: Statuses after which the payment has been settled to the merchant balance.
SETTLED_STATUSES = frozenset({"SWEPT", "FINISHED"})

#: Terminal statuses without a settlement.
FAILED_STATUSES = frozenset({"EXPIRED", "CANCELLED", "FAILED"})

_PAYMENT_ID_RE = re.compile(r"[0-9a-fA-F]{24}")
_IDEMPOTENCY_KEY_RE = re.compile(r"[\x21-\x7e]{1,255}")
_CHECKOUT_PATH_RE = re.compile(r"/(?![/\\])[^\\\s\x00-\x1f\x7f]*")
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})


class _Secret:
    """Holds the API key so that repr(), vars() and error reporters show it masked."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so the bearer token never leaves the Liddie origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are not followed", headers, fp)


# The transport returns (status, body_bytes). Injectable for tests.
Transport = Callable[[urllib.request.Request, float], "tuple[int, bytes]"]


def _default_transport(request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read() if err.fp is not None else b""


def assert_payment_id(payment_id: object) -> str:
    """Validate a payment id before it is placed in a URL path."""
    if not isinstance(payment_id, str) or not _PAYMENT_ID_RE.fullmatch(payment_id):
        raise LiddieError("payment_id must be a 24-character hexadecimal id")
    return payment_id


class LiddieClient:
    """Client for the Liddie merchant API.

    Args:
        api_key: Secret key, ``lid_test_...`` (sandbox) or ``lid_live_...`` (production).
        environment: ``"sandbox"`` (default) or ``"production"``.
        timeout: Per-request timeout in seconds.
        max_retries: Retries on 429/502/503/504 and network errors, for reads and
            payment creation (which is idempotent).
    """

    def __init__(
        self,
        api_key: str,
        environment: Environment = "sandbox",
        *,
        timeout: float = 15.0,
        max_retries: int = 2,
        transport: Transport | None = None,
    ) -> None:
        env = ENVIRONMENTS.get(environment)
        if env is None:
            raise LiddieError(f'Unknown environment "{environment}" (use "sandbox" or "production")')
        if not isinstance(api_key, str) or not api_key.startswith(env.key_prefix):
            raise LiddieError(f"The {environment} environment needs a secret key starting with {env.key_prefix}")
        if "\r" in api_key or "\n" in api_key:
            raise LiddieError("The API key contains invalid characters")
        self._api_key = _Secret(api_key)
        self._env = env
        self._timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._transport = transport or _default_transport

    def __repr__(self) -> str:
        return f"LiddieClient(environment={self._env.api_base!r})"

    # Payments --------------------------------------------------------------

    def create_payment(
        self,
        amount: int | float | str | Decimal,
        *,
        currency: str | None = None,
        fiat_currency: Literal["USD", "EUR"] | None = None,
        merchant_order_id: str | None = None,
        customer_id: str | None = None,
        extra_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        invoice_callback_url: str | None = None,
        invoice_cancel_url: str | None = None,
        ipn_callback_url: str | None = None,
        expires_in: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a payment. ``amount`` is a FIAT amount in your display currency.

        An Idempotency-Key is always sent; pass your own (for example the order id)
        so a retry after a crash never creates a second invoice. The result has an
        extra ``checkoutUrl`` field with the full hosted checkout link.
        """
        key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        if not _IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise LiddieError("idempotency_key must be 1-255 printable ASCII characters without spaces")
        fields = {
            "amount": _fiat_amount(amount),
            "currency": currency,
            "fiatCurrency": fiat_currency,
            "merchantOrderId": merchant_order_id,
            "customerId": customer_id,
            "extraId": extra_id,
            "metadata": dict(metadata) if metadata is not None else None,
            "invoiceCallbackUrl": invoice_callback_url,
            "invoiceCancelUrl": invoice_cancel_url,
            "ipnCallbackUrl": ipn_callback_url,
            "expiresIn": expires_in,
        }
        body = {name: value for name, value in fields.items() if value is not None}
        payment = self._request("POST", "/api/v1/payments", body=body, headers={"Idempotency-Key": key}, retry=True)
        payment["checkoutUrl"] = self.checkout_url(payment.get("invoiceUrl"))
        return payment

    def get_payment(self, payment_id: str) -> dict[str, Any]:
        """Read one payment. This is the source of truth before fulfilling an order."""
        return self._request("GET", f"/api/v1/payments/{assert_payment_id(payment_id)}", retry=True)

    def list_payments(self, **filters: str | int | None) -> dict[str, Any]:
        """List payments: ``{"items": [...], "total": n}``.

        Filters: ``status``, ``currency``, ``from_`` (sent as ``from``), ``to``, ``q``,
        ``page``, ``limit``.
        """
        query = {("from" if name == "from_" else name): str(value) for name, value in filters.items() if value not in (None, "")}
        suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
        return self._request("GET", f"/api/v1/payments{suffix}", retry=True)

    def cancel_payment(self, payment_id: str) -> dict[str, Any]:
        """Cancel a payment that has received nothing yet."""
        return self._request("POST", f"/api/v1/payments/{assert_payment_id(payment_id)}/cancel", body={})

    def simulate_payment(
        self,
        payment_id: str,
        scenario: Literal["paid", "partial", "underpaid", "overpaid", "expire", "cancel"],
        *,
        amount: str | None = None,
        confirmations: Literal["instant", "stepped"] | None = None,
    ) -> dict[str, Any]:
        """Sandbox only: simulate a deposit on one of your sandbox payments."""
        if self._env is not ENVIRONMENTS["sandbox"]:
            raise LiddieError("simulate_payment is only available in the sandbox")
        body: dict[str, Any] = {"scenario": scenario}
        if amount is not None:
            body["amount"] = amount
        if confirmations is not None:
            body["confirmations"] = confirmations
        result = self._request("POST", f"/api/v1/sandbox/payments/{assert_payment_id(payment_id)}/simulate", body=body)
        data = result.get("data")
        return data if isinstance(data, dict) else result

    def checkout_url(self, invoice_url: object) -> str | None:
        """Turn the relative ``invoiceUrl`` into the full hosted checkout link."""
        # Only a same-origin path: "//host" and backslashes would resolve to another origin.
        if not isinstance(invoice_url, str) or not _CHECKOUT_PATH_RE.fullmatch(invoice_url):
            return None
        return self._env.checkout_base + invoice_url

    # Transport ------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        retry: bool = False,
    ) -> dict[str, Any]:
        url = self._env.api_base + path
        all_headers = {
            "Authorization": f"Bearer {self._api_key.reveal()}",
            "Accept": "application/json",
            "User-Agent": "liddie-python/0.1.0",
            **({"Content-Type": "application/json"} if body is not None else {}),
            **(headers or {}),
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        attempts = self._max_retries + 1 if retry else 1
        last_error: LiddieError | None = None

        for attempt in range(attempts):
            if attempt > 0:
                time.sleep(min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25))
            request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
            try:
                status, raw = self._transport(request, self._timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                last_error = LiddieError(f"Request to Liddie failed: {type(err).__name__}")
                continue
            parsed = _parse_json(raw, status)
            if 200 <= status < 300:
                return parsed if isinstance(parsed, dict) else {}
            last_error = _to_error(status, parsed)
            if status not in _RETRYABLE_STATUS:
                break

        assert last_error is not None
        raise last_error


def _fiat_amount(amount: object) -> int | float:
    """Validate a positive fiat amount and return it as a JSON number."""
    if isinstance(amount, bool):
        raise LiddieError("amount must be a positive fiat amount")
    try:
        value = Decimal(str(amount)) if isinstance(amount, (int, float, str, Decimal)) else None
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite() or value <= 0:
        raise LiddieError("amount must be a positive fiat amount")
    number = float(value)
    if not math.isfinite(number):
        raise LiddieError("amount must be a positive fiat amount")
    return int(value) if value == value.to_integral_value() else number


def _parse_json(raw: bytes, status: int) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"error": f"Unexpected non-JSON response (HTTP {status})"}


def _to_error(status: int, body: Any) -> LiddieError:
    # The API uses two error shapes: {"error":"message"} and {"ok":false,"error":{"code","message"}}.
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return LiddieError(str(err.get("message") or f"HTTP {status}"), status=status, code=err.get("code"), body=body)
    return LiddieError(err if isinstance(err, str) else f"HTTP {status}", status=status, body=body)
