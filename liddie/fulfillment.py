"""Decide what to do with an order after a verified webhook."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Literal

from .client import SETTLED_STATUSES

Decision = Literal["fulfil", "underpaid", "review", "expired", "cancelled", "pending"]


# The event Liddie sends once a payment is settled to you.
_FINAL_EVENT = "payment.finished"


def decide_fulfilment(webhook_payload: Mapping[str, Any] | None, payment: Mapping[str, Any] | None) -> Decision:
    """Combine the verified webhook with the payment read back from the API.

    - ``"fulfil"``: settled and fully paid, ship the order.
    - ``"underpaid"``: settled, but short. Money received, order NOT fulfilled.
    - ``"review"``: money received outside the normal flow, a repeat deposit to an
      already settled address (a child payment) or an accepted wrong-currency deposit,
      or a webhook that does not describe the payment passed in, or a
      payment.finished that reports another amount than the API.
      Credit the customer and review by hand; never ship automatically.
    - ``"expired"``: the invoice expired before it was fully paid. NOT final: a late deposit to the same
      address can still settle it, and a later delivery will say so.
    - ``"cancelled"``: cancelled before anything was paid.
    - ``"pending"``: nothing to do yet; a later delivery carries the final state.
    """
    webhook_payload = webhook_payload or {}
    payment = payment or {}
    status = payment.get("status")
    if not isinstance(status, str):
        status = ""
    if status == "EXPIRED":
        return "expired"
    if status in ("CANCELLED", "FAILED"):
        return "cancelled"
    if status not in SETTLED_STATUSES:
        return "pending"

    # The webhook must describe the payment that was read back.
    webhook_payment_id = webhook_payload.get("paymentId")
    if not isinstance(webhook_payment_id, str) or webhook_payment_id != payment.get("_id"):
        return "review"

    # A repeat deposit (child payment) or an accepted wrong-currency deposit is money
    # received, but its amount was set to whatever arrived, so `underpaid` is always
    # false on it and says nothing about the original order.
    if _is_out_of_band(webhook_payload) or _is_out_of_band(payment):
        return "review"

    # The `underpaid` verdict lives on the signed webhook, not on the payment detail.
    # It only describes the payment if both report the same amount received. An older
    # delivery processed late describes an earlier state, so wait for the final one; but
    # the final delivery itself is sent once, so a mismatch there needs a person.
    paid_in_webhook = webhook_payload.get("amountPaid")
    paid_now = payment.get("amountPaid")
    if not (_is_number(paid_in_webhook) and _is_number(paid_now) and paid_in_webhook == paid_now):
        return "review" if webhook_payload.get("event") == _FINAL_EVENT else "pending"

    # A settled payment can still be short. Anything but an explicit False means "do not ship".
    if webhook_payload.get("underpaid") is not False:
        return "underpaid"
    return "fulfil"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_out_of_band(body: Mapping[str, Any]) -> bool:
    return body.get("repeatDeposit") is True or body.get("parentPaymentId") is not None or body.get("crossChainProcessed") is True
