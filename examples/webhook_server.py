"""Production-shaped webhook receiver using only the standard library.

    LIDDIE_API_KEY=lid_test_... LIDDIE_WEBHOOK_SECRET=... python examples/webhook_server.py

Flow for every delivery:
  1. read the RAW body (size-capped) and verify the signature and timestamp;
  2. skip deliveries already processed (dedupe on the signed dedupe_key);
  3. read the payment back from the API: the webhook is a notification, not proof;
  4. fulfil only a settled payment that is not underpaid, once per order; send repeat
     and wrong-currency deposits to review;
  5. answer 2xx only after the work is durably done, so Liddie retries on failure.

With Flask, Django or FastAPI the steps are the same: pass ``request.get_data()``,
``request.body`` or ``await request.body()`` (the raw bytes) to ``verify_webhook``.
"""

import logging
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from liddie import LiddieClient, LiddieError, decide_fulfilment, verify_webhook

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("liddie-webhook")

PORT = int(os.environ.get("PORT", "3000"))
MAX_BODY_BYTES = 1024 * 1024
REQUEST_DEADLINE_SECONDS = 30  # a whole request, from first byte to reply, must finish by then
MAX_CONNECTIONS = 64
WEBHOOK_SECRET = os.environ.get("LIDDIE_WEBHOOK_SECRET", "")
if not WEBHOOK_SECRET:
    raise SystemExit("Set LIDDIE_WEBHOOK_SECRET")

liddie = LiddieClient(os.environ.get("LIDDIE_API_KEY", ""), os.environ.get("LIDDIE_ENV", "sandbox"))  # type: ignore[arg-type]

# Replace both stores with your database. In-memory state is lost on restart.
#
# Deliveries: a table with a PRIMARY KEY on dedupe_key. Insert the key FIRST, in the same
# transaction as the order update, and commit only when the work is done: a concurrent
# duplicate then blocks on (or fails at) the key instead of running twice, and a failure
# rolls the key back so Liddie's retry is processed.
_lock = threading.Lock()
_processed: set[str] = set()
_in_flight: set[str] = set()
_paid_orders: set[str] = set()


class RetryLaterError(Exception):
    """The delivery should be retried later rather than recorded."""


# Orders are matched by the paymentId you stored when you created the payment, never
# by merchantOrderId: a repeat deposit creates a child payment that inherits the
# parent's merchantOrderId and metadata.
def find_order_by_payment_id(payment_id: str) -> str | None:
    # SELECT id FROM orders WHERE liddie_payment_id = %s
    return f"order-for-{payment_id}"


def mark_paid(order_id: str, payment: dict[str, Any]) -> None:
    # Several deliveries of one payment can each say "fulfil" (a late payment.confirming
    # retried after payment.finished, for example). Ship only on the transition to paid:
    # UPDATE orders SET status='paid' WHERE id=%s AND status<>'paid', then check the row count.
    with _lock:
        if order_id in _paid_orders:
            return
        _paid_orders.add(order_id)
    log.info("Order %s paid: credited %s %s. Ship it now.", order_id, payment.get("netAmount"), payment.get("currency"))


def handle_delivery(dedupe_key: str, payload: dict[str, Any]) -> bool:
    """Process one verified delivery; True when it is done and its key may be recorded."""
    payment_id = str(payload.get("paymentId", ""))
    # Source of truth: the payment as Liddie reports it now, under YOUR API key
    # (a payment of another merchant answers 404).
    payment = liddie.get_payment(payment_id)
    decision = decide_fulfilment(payload, payment)

    if decision == "pending":
        # payment.finished is sent once: if the API does not show it settled yet, ask
        # Liddie to retry instead of dropping it. Earlier events are informational; keep
        # the key unrecorded so a replay from the dashboard is processed again.
        if payload.get("event") == "payment.finished":
            raise RetryLaterError(f"payment {payment_id} is {payment.get('status')}")
        log.info("Delivery %s: payment is %s, nothing to do yet", dedupe_key, payment.get("status"))
        return False
    # Repeat and wrong-currency deposits go to a person, whatever order they point at.
    if decision == "review":
        log.warning(
            "Payment %s needs review (repeat or wrong-currency deposit, or an amount mismatch: %s %s). Do not ship automatically.",
            payment_id,
            payment.get("amountPaid"),
            payment.get("currency"),
        )
        return True

    order_id = find_order_by_payment_id(payment_id)
    if order_id is None:
        log.warning("Delivery %s: no order for payment %s; review it by hand", dedupe_key, payment_id)
        return True
    if decision == "fulfil":
        mark_paid(order_id, payment)
    elif decision == "underpaid":
        log.info(
            "Order %s underpaid: received %s of %s %s. Do not ship.",
            order_id,
            payment.get("amountPaid"),
            payment.get("amount"),
            payment.get("currency"),
        )
    elif decision == "expired":
        log.info("Order %s expired before it was fully paid. Keep it reopenable: a late deposit can still settle it.", order_id)
    else:
        log.info("Order %s cancelled", order_id)
    return True


class WebhookHandler(BaseHTTPRequestHandler):
    # Each socket read times out; the server below also enforces a whole-request deadline.
    timeout = 10

    def _reply(self, status: int, text: str) -> None:
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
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

        # Dedupe on the key built from signed fields; the delivery-id header is not signed.
        delivery_id = verified.dedupe_key
        with _lock:
            if delivery_id in _processed:
                return self._reply(200, "Already processed")
            if delivery_id in _in_flight:
                return self._reply(409, "Delivery in progress")
            _in_flight.add(delivery_id)

        try:
            if handle_delivery(delivery_id, verified.payload):
                with _lock:
                    _processed.add(delivery_id)
            return self._reply(200, "OK")
        except (LiddieError, OSError, RetryLaterError) as err:
            # A non-2xx answer makes Liddie retry with backoff.
            log.error("Delivery %s failed: %s", delivery_id, err)
            return self._reply(500, "Retry later")
        finally:
            with _lock:
                _in_flight.discard(delivery_id)

    def log_message(self, *args: Any) -> None:
        pass


class BoundedServer(ThreadingHTTPServer):
    """Caps concurrent connections and closes any request still open after the deadline,
    so slow clients (one byte every few seconds) cannot pin threads."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, WebhookHandler)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        watchdog = threading.Timer(REQUEST_DEADLINE_SECONDS, _force_close, args=(request,))
        watchdog.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            watchdog.cancel()
            self._slots.release()


def _force_close(request: socket.socket) -> None:
    try:
        request.shutdown(socket.SHUT_RDWR)
    except OSError:
        log.debug("Connection already closed")


if __name__ == "__main__":
    log.info("Listening on http://localhost:%d/webhooks/liddie", PORT)
    BoundedServer(("0.0.0.0", PORT)).serve_forever()
