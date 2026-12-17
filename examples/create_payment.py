"""Create a payment and print the hosted checkout link.

    LIDDIE_API_KEY=lid_test_... python examples/create_payment.py

Send the payer to ``checkoutUrl``. Do NOT ship the order yet: wait for the signed
webhook (see webhook_server.py), then confirm the payment with the API.
"""

import os
import sys
import time

from liddie import LiddieClient, LiddieError


def main() -> int:
    liddie = LiddieClient(os.environ.get("LIDDIE_API_KEY", ""), os.environ.get("LIDDIE_ENV", "sandbox"))  # type: ignore[arg-type]
    order_id = f"order-{int(time.time())}"

    try:
        payment = liddie.create_payment(
            "49.90",  # fiat, in your display currency (USD or EUR)
            currency="USDT_TRC20",  # omit to let the payer pick a coin on the checkout
            merchant_order_id=order_id,
            metadata={"orderId": order_id, "plan": "pro-monthly"},
            invoice_callback_url="https://example.com/thank-you",  # must be a public HTTPS URL that resolves
            expires_in=3600,
            idempotency_key=order_id,  # a retry with the same order never creates a second invoice
        )
    except LiddieError as err:
        detail = f"{err.status or 'no status'}{', ' + err.code if err.code else ''}"
        print(f"Liddie error ({detail}): {err}", file=sys.stderr)
        return 1

    print("Payment created")
    print("  id:          ", payment["paymentId"])
    print("  status:      ", payment["status"])
    print("  pay exactly: ", payment.get("amount"), payment.get("currency"))
    print("  to address:  ", payment.get("depositAddress"))
    print("  checkout:    ", payment["checkoutUrl"])
    # Store payment["paymentId"] on your order: webhooks are matched to orders by it.
    return 0


if __name__ == "__main__":
    sys.exit(main())
