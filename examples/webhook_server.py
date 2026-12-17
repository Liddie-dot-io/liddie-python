"""Production-shaped webhook receiver using only the standard library.

    LIDDIE_API_KEY=lid_test_... LIDDIE_WEBHOOK_SECRET=... python examples/webhook_server.py

Flow for every delivery:
  1. read the RAW body (size-capped) and verify the signature and timestamp;
  2. skip deliveries already processed (dedupe on x-liddie-delivery-id);
  3. read the payment back from the API: the webhook is a notification, not proof;
  4. fulfil only a settled payment that is not underpaid;
  5. answer 2xx only after the work is durably done, so Liddie retries on failure.

With Flask, Django or FastAPI the steps are the same: pass ``request.get_data()``,
``request.body`` or ``await request.body()`` (the raw bytes) to ``verify_webhook``.
"""

import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from liddie import LiddieClient, LiddieError, decide_fulfilment, verify_webhook

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("liddie-webhook")

PORT = int(os.environ.get("PORT", "3000"))
MAX_BODY_BYTES = 1024 * 1024
WEBHOOK_SECRET = os.environ.get("LIDDIE_WEBHOOK_SECRET", "")
if not WEBHOOK_SECRET:
    raise SystemExit("Set LIDDIE_WEBHOOK_SECRET")

liddie = LiddieClient(os.environ.get("LIDDIE_API_KEY", ""), os.environ.get("LIDDIE_ENV", "sandbox"))  # type: ignore[arg-type]

# Replace with your database: a table with a UNIQUE constraint on delivery_id,
# and your orders table. In-memory state is lost on restart.
_lock = threading.Lock()
_processed: set[str] = set()
_in_flight: set[str] = set()


def mark_paid(order_id: Any, payment: dict) -> None:
    # Idempotent in your database: UPDATE orders SET status='paid' WHERE id=%s AND status<>'paid'
    log.info("Order %s paid: credited %s %s", order_id, payment.get("netAmount"), payment.get("currency"))


def mark_underpaid(order_id: Any, payment: dict) -> None:
    log.info("Order %s underpaid: received %s of %s %s. Do not ship.", order_id, payment.get("amountPaid"), payment.get("amount"), payment.get("currency"))


def mark_failed(order_id: Any, payment: dict) -> None:
    log.info("Order %s not paid: %s", order_id, payment.get("status"))


def handle_delivery(delivery_id: str, payload: dict) -> None:
    # Source of truth: the payment as Liddie reports it now, under YOUR API key
    # (a payment of another merchant answers 404).
    payment = liddie.get_payment(str(payload.get("paymentId", "")))
    # Use the order reference stored on the payment you just read back.
    order_id = payment.get("merchantOrderId") or (payment.get("metadata") or {}).get("orderId")

    decision = decide_fulfilment(payload, payment)
    if decision == "fulfil":
        mark_paid(order_id, payment)
    elif decision == "underpaid":
        mark_underpaid(order_id, payment)
    elif decision == "failed":
        mark_failed(order_id, payment)
    else:
        log.info("Delivery %s: payment is %s, nothing to do yet", delivery_id, payment.get("status"))


class WebhookHandler(BaseHTTPRequestHandler):
    def _reply(self, status: int, text: str) -> None:
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/webhooks/liddie":
            return self._reply(404, "Not found")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._reply(411, "Length required")
        if length < 0 or length > MAX_BODY_BYTES:
            return self._reply(413, "Body too large")
        raw_body = self.rfile.read(length)

        verified = verify_webhook(raw_body, dict(self.headers.items()), WEBHOOK_SECRET)
        if not verified.ok:
            log.warning("Rejected webhook: %s", verified.reason)
            return self._reply(401, "Invalid signature")

        delivery_id = verified.delivery_id
        if not delivery_id:
            return self._reply(400, "Missing delivery id")
        with _lock:
            if delivery_id in _processed:
                return self._reply(200, "Already processed")
            if delivery_id in _in_flight:
                return self._reply(409, "Delivery in progress")
            _in_flight.add(delivery_id)

        try:
            handle_delivery(delivery_id, verified.payload)
            with _lock:
                _processed.add(delivery_id)
            return self._reply(200, "OK")
        except (LiddieError, OSError) as err:
            # A non-2xx answer makes Liddie retry with backoff.
            log.error("Delivery %s failed: %s", delivery_id, err)
            return self._reply(500, "Retry later")
        finally:
            with _lock:
                _in_flight.discard(delivery_id)

    def log_message(self, *args: Any) -> None:
        pass


if __name__ == "__main__":
    log.info("Listening on http://localhost:%d/webhooks/liddie", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), WebhookHandler).serve_forever()
