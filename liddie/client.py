"""Minimal, dependency-free client for the Liddie merchant API.

Security choices:
- The API key is only ever sent to the fixed Liddie origin of the chosen environment.
- Redirects are refused, so the Authorization header can never be forwarded elsewhere.
- Every request has a timeout.
- The key is never included in errors or logs.
"""

from __future__ import annotations

import http.client
import json
import math
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NoReturn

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
_API_KEY_BODY_RE = re.compile(r"[A-Za-z0-9_-]{8,256}")
_AMOUNT_STRING_RE = re.compile(r"[0-9]{1,12}(\.[0-9]{1,8})?")
_MAX_FIAT_AMOUNT = Decimal("999999999999")
# Integers are bounded against an int: comparing a huge int with a Decimal converts it
# to a string in the pure-Python decimal module, which raises past 4300 digits.
_MAX_FIAT_INTEGER = 999_999_999_999
# A JSON number is a double: beyond 15 significant digits it no longer holds the exact decimal.
_MAX_SIGNIFICANT_DIGITS = 15
_MAX_RETRIES_LIMIT = 10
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

    def __reduce__(self) -> NoReturn:
        # pickle, copy and deepcopy would otherwise carry the key in clear.
        raise TypeError("The API key cannot be pickled or copied")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so the bearer token never leaves the Liddie origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: PLR0917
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
        env = ENVIRONMENTS.get(environment) if isinstance(environment, str) else None
        if env is None:
            raise LiddieError('Unknown environment (use "sandbox" or "production")')
        if not isinstance(api_key, str) or not api_key.startswith(env.key_prefix):
            raise LiddieError(f"The {environment} environment needs a secret key starting with {env.key_prefix}")
        # Secret keys are lid_test_ / lid_live_ followed by base64url characters. A strict
        # check keeps control and non-ASCII characters (which would surface the key in
        # transport errors) out.
        if not _API_KEY_BODY_RE.fullmatch(api_key[len(env.key_prefix) :]):
            raise LiddieError("The API key is malformed (check for spaces or hidden characters)")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (0 < timeout < math.inf):
            raise LiddieError("timeout must be a positive, finite number of seconds")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= _MAX_RETRIES_LIMIT:
            raise LiddieError(f"max_retries must be an integer from 0 to {_MAX_RETRIES_LIMIT}")
        self._api_key = _Secret(api_key)
        self._env = env
        self._timeout = float(timeout)
        self._max_retries = max_retries
        self._transport = transport or _default_transport

    def __repr__(self) -> str:
        return f"LiddieClient(environment={self._env.api_base!r})"

    def __reduce__(self) -> NoReturn:
        raise TypeError("A LiddieClient cannot be pickled or copied; create a new one from your configuration")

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
        if not isinstance(key, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(key):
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
        scenario: Literal[
            "paid",
            "partial",
            "underpaid",
            "overpaid",
            "expire",
            "cancel",
            "wrong_currency",
            "repeat_deposit",
            "aml_flag",
        ],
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
        # The Authorization header is added inside _build_request, so no local variable
        # of this frame (which error reporters capture) ever holds the key in clear.
        plain_headers = {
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
                jitter = random.uniform(0, 0.25)  # noqa: S311 (retry jitter, not a secret)
                time.sleep(min(8.0, 0.5 * 2 ** (attempt - 1)) + jitter)
            request = _build_request(url, data, plain_headers, method, self._api_key)
            try:
                status, raw = self._transport(request, self._timeout)
            except (OSError, ValueError, http.client.HTTPException) as err:
                # OSError covers URLError, timeouts and TLS errors; ValueError covers
                # UnicodeError. Only the type name is kept: messages can echo request data.
                last_error = LiddieError(f"Request to Liddie failed: {type(err).__name__}")
                continue
            parsed = _parse_json(raw, status)
            if 200 <= status < 300:
                return parsed if isinstance(parsed, dict) else {}
            last_error = _to_error(status, parsed)
            if status not in _RETRYABLE_STATUS:
                break

        raise last_error or LiddieError("Request to Liddie failed")


def _build_request(url: str, data: bytes | None, headers: Mapping[str, str], method: str, api_key: _Secret) -> urllib.request.Request:
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)  # noqa: S310 (URL is a fixed https Liddie origin)
    request.add_header("Authorization", "Bearer " + api_key.reveal())
    return request


def _fiat_amount(amount: object) -> int | float:
    """Validate a positive fiat amount and return it as a JSON number.

    Numbers are checked through their exact decimal form and strings must be plain
    ASCII decimals such as "49.90": no sign, exponent, underscores, whitespace or
    non-ASCII digits. Both are limited to 12 integer digits, 8 decimals and 15
    significant digits, so the amount sent is exactly the amount meant.
    """
    message = "amount must be a positive fiat amount with at most 8 decimals and 15 significant digits, for example 49.90"
    if isinstance(amount, bool):
        raise LiddieError(message)
    if isinstance(amount, str):
        decimal = amount
    elif isinstance(amount, int):
        if not 0 < amount <= _MAX_FIAT_INTEGER:
            raise LiddieError(message)
        decimal = str(amount)
    elif isinstance(amount, float):
        if not math.isfinite(amount):
            raise LiddieError(message)
        decimal = repr(amount)  # the shortest form that round-trips
    elif isinstance(amount, Decimal):
        if not amount.is_finite():
            raise LiddieError(message)
        decimal = format(amount.normalize(), "f")
    else:
        raise LiddieError(message)
    if not (decimal.isascii() and _AMOUNT_STRING_RE.fullmatch(decimal)):
        raise LiddieError(message)
    if _significant_digits(decimal) > _MAX_SIGNIFICANT_DIGITS:
        raise LiddieError(message)
    value = Decimal(decimal)
    if value <= 0 or value > _MAX_FIAT_AMOUNT:
        raise LiddieError(message)
    return int(value) if value == value.to_integral_value() else float(value)


def _significant_digits(decimal: str) -> int:
    """Significant digits of a plain decimal string ("0012.50" has 3)."""
    integer, _, fraction = decimal.partition(".")
    return len((integer + fraction.rstrip("0")).lstrip("0"))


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
