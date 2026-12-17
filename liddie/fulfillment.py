"""Decide what to do with an order after a verified webhook."""

from __future__ import annotations

from typing import Any, Literal, Mapping

from .client import FAILED_STATUSES, SETTLED_STATUSES

Decision = Literal["fulfil", "underpaid", "failed", "pending"]


def decide_fulfilment(webhook_payload: Mapping[str, Any] | None, payment: Mapping[str, Any] | None) -> Decision:
    """Combine the verified webhook with the payment read back from the API.

    - ``"fulfil"``: settled and fully paid, ship the order.
    - ``"underpaid"``: settled, but short. Money received, order NOT fulfilled.
    - ``"failed"``: expired or cancelled without settlement.
    - ``"pending"``: nothing to do yet; a later delivery carries the final state.
    """
    webhook_payload = webhook_payload or {}
    payment = payment or {}
    status = str(payment.get("status", ""))
    if status in FAILED_STATUSES:
        return "failed"
    if status not in SETTLED_STATUSES:
        return "pending"
    # The `underpaid` verdict lives on the signed webhook, not on the payment detail.
    # It only describes the payment if both report the same amount received; an older
    # delivery processed late describes an earlier state, so wait for the final one.
    if webhook_payload.get("amountPaid") != payment.get("amountPaid"):
        return "pending"
    # A settled payment can still be short. Anything but an explicit False means "do not ship".
    if webhook_payload.get("underpaid") is not False:
        return "underpaid"
    return "fulfil"
