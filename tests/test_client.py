import copy
import json
import pickle
import threading
import traceback
import unittest
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from liddie import LiddieClient, LiddieError
from liddie.client import _default_transport

KEY = "lid_test_0123456789abcdef"
PAYMENT_ID = "6a0000000000000000000001"


class FakeTransport:
    """Records requests and answers from a queue of (status, body) or exceptions."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        nxt = self.responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        status, body = nxt
        return status, (json.dumps(body).encode() if body is not None else b"")

    def header(self, index, name):
        return dict(self.requests[index].header_items()).get(name.capitalize()) or self.requests[index].get_header(name)

    def json_body(self, index):
        return json.loads(self.requests[index].data)


def make_client(transport, **extra):
    return LiddieClient(KEY, transport=transport, max_retries=extra.pop("max_retries", 0), **extra)


class ConstructionTest(unittest.TestCase):
    def test_should_refuse_a_key_of_the_other_environment(self):
        with self.assertRaises(LiddieError):
            LiddieClient("lid_live_0123456789abcdef")
        with self.assertRaises(LiddieError):
            LiddieClient(KEY, "production")

    def test_should_refuse_an_unknown_environment_and_a_missing_key(self):
        with self.assertRaises(LiddieError):
            LiddieClient(KEY, "staging")  # type: ignore[arg-type]
        with self.assertRaises(LiddieError):
            LiddieClient(None)  # type: ignore[arg-type]

    def test_should_refuse_a_timeout_or_retry_count_that_would_disable_a_safeguard(self):
        for extra in (
            {"timeout": None},
            {"timeout": 0},
            {"timeout": float("inf")},
            {"timeout": True},
            {"max_retries": -1},
            {"max_retries": 11},
            {"max_retries": 1.5},
            {"max_retries": True},
        ):
            with self.subTest(extra=extra), self.assertRaises(LiddieError):
                LiddieClient(KEY, **extra)  # type: ignore[arg-type]

    def test_should_refuse_to_pickle_or_copy_the_key(self):
        client = LiddieClient(KEY)
        for clone in (pickle.dumps, copy.copy, copy.deepcopy):
            with self.subTest(clone=clone.__name__), self.assertRaises(TypeError):
                clone(client)
        with self.assertRaises(TypeError):
            pickle.dumps(client._api_key)

    def test_should_refuse_a_key_with_a_line_break(self):
        with self.assertRaises(LiddieError):
            LiddieClient(KEY + "\r\nX-Evil: 1")

    def test_should_refuse_keys_with_hidden_characters(self):
        for bad in (KEY + "\x00", KEY + "\x0b", KEY + "\x7f", KEY + " ", KEY + "\u200b", KEY + "ü", "lid_test_", "lid_test_short"):
            with self.subTest(bad=bad), self.assertRaises(LiddieError):
                LiddieClient(bad)

    def test_should_keep_the_key_out_of_traceback_frame_locals(self):
        transport = FakeTransport((503, {"error": "down"}))
        try:
            make_client(transport).get_payment(PAYMENT_ID)
        except LiddieError as err:
            for frame, _ in traceback.walk_tb(err.__traceback__):
                for name, value in frame.f_locals.items():
                    self.assertNotIn(KEY, repr(value), f"{frame.f_code.co_name}.{name}")
        else:
            self.fail("no error raised")

    def test_should_never_reveal_the_key(self):
        client = make_client(FakeTransport())
        self.assertNotIn(KEY, repr(client))
        self.assertNotIn(KEY, str(vars(client)))
        with self.assertRaises(LiddieError) as ctx:
            LiddieClient("lid_live_supersecret")
        self.assertNotIn("supersecret", str(ctx.exception))


class CreatePaymentTest(unittest.TestCase):
    def test_should_post_with_auth_and_idempotency_to_the_sandbox(self):
        transport = FakeTransport((201, {"paymentId": PAYMENT_ID, "status": "WAITING", "invoiceUrl": "/i/abc123"}))
        payment = make_client(transport).create_payment("25", currency="USDT_TRC20", merchant_order_id="SO-1", idempotency_key="order-1")
        request = transport.requests[0]
        self.assertEqual(request.full_url, "https://sandbox.liddie.io/api/v1/payments")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
        self.assertEqual(request.get_header("Idempotency-key"), "order-1")
        self.assertEqual(transport.json_body(0), {"amount": 25, "currency": "USDT_TRC20", "merchantOrderId": "SO-1"})
        self.assertEqual(payment["checkoutUrl"], "https://sandbox.liddie.io/i/abc123")

    def test_should_use_production_origins_with_a_live_key(self):
        transport = FakeTransport((201, {"paymentId": PAYMENT_ID, "invoiceUrl": "/i/abc123"}))
        payment = LiddieClient("lid_live_0123456789abcdef", "production", transport=transport).create_payment(10)
        self.assertEqual(transport.requests[0].full_url, "https://api.liddie.io/api/v1/payments")
        self.assertEqual(payment["checkoutUrl"], "https://dash.liddie.io/i/abc123")

    def test_should_send_decimal_amounts_as_json_numbers(self):
        transport = FakeTransport((201, {}), (201, {}))
        make_client(transport).create_payment(Decimal("49.90"))
        make_client(transport).create_payment(49.9)
        self.assertEqual(transport.json_body(0)["amount"], 49.9)
        self.assertEqual(transport.json_body(1)["amount"], 49.9)

    def test_should_reuse_the_generated_idempotency_key_on_retry(self):
        transport = FakeTransport(
            (503, {"ok": False, "error": {"code": "SWEEP_COST_UNPRICED", "message": "retry"}}), (201, {"paymentId": PAYMENT_ID})
        )
        with mock.patch("liddie.client.time.sleep"):
            make_client(transport, max_retries=1).create_payment(10)
        first, second = (r.get_header("Idempotency-key") for r in transport.requests)
        self.assertRegex(first, r"^[0-9a-f-]{36}$")
        self.assertEqual(first, second)

    def test_should_reject_invalid_amounts_before_any_request(self):
        transport = FakeTransport()
        for amount in (
            0,
            -1,
            "abc",
            float("nan"),
            float("inf"),
            None,
            True,
            "1e400",
            Decimal("-0.01"),
            "1e2",
            "5_000",
            " 5",
            "٥",
            "99999999999.99999999",
            "123456789012.12345678",
            49.123456789,
            1e-7,
            1e21,
            10**5000,
            Decimal("49.123456789"),
            Decimal("NaN"),
            0.1 + 0.2,
            "-5",
            ".5",
            "19.999999999",
            "1234567890123",
            1e13,
            "0.00",
            [],
            Decimal("1e-999999"),
        ):
            with self.subTest(amount=_label(amount)), self.assertRaises(LiddieError):
                make_client(transport).create_payment(amount)  # type: ignore[arg-type]
        self.assertEqual(transport.requests, [])

    def test_should_reject_an_idempotency_key_with_spaces(self):
        with self.assertRaises(LiddieError):
            make_client(FakeTransport()).create_payment(1, idempotency_key="has space")


class ReadAndErrorTest(unittest.TestCase):
    def test_should_refuse_payment_ids_that_are_not_24_hex(self):
        transport = FakeTransport()
        for bad in ("../api-keys", PAYMENT_ID + "/cancel", "", "x" * 24, 42, PAYMENT_ID + "\n"):
            with self.subTest(bad=bad), self.assertRaises(LiddieError):
                make_client(transport).get_payment(bad)  # type: ignore[arg-type]
        self.assertEqual(transport.requests, [])

    def test_should_map_the_legacy_error_shape(self):
        with self.assertRaises(LiddieError) as ctx:
            make_client(FakeTransport((404, {"error": "Payment not found"}))).get_payment(PAYMENT_ID)
        self.assertEqual((ctx.exception.status, str(ctx.exception)), (404, "Payment not found"))

    def test_should_map_the_enveloped_error_shape(self):
        transport = FakeTransport((409, {"ok": False, "error": {"code": "DISPLAY_CURRENCY_CHANGED", "message": "changed"}}))
        with self.assertRaises(LiddieError) as ctx:
            make_client(transport).create_payment(1)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "DISPLAY_CURRENCY_CHANGED"))

    def test_should_not_retry_a_4xx_nor_a_cancel(self):
        transport = FakeTransport((400, {"error": "Payment creation failed"}), (201, {}))
        with self.assertRaises(LiddieError):
            make_client(transport, max_retries=2).create_payment(1)
        self.assertEqual(len(transport.requests), 1)
        transport = FakeTransport((503, {}), (200, {"success": True}))
        with self.assertRaises(LiddieError):
            make_client(transport, max_retries=2).cancel_payment(PAYMENT_ID)
        self.assertEqual(len(transport.requests), 1)

    def test_should_wrap_network_errors_without_the_key(self):
        transport = FakeTransport(OSError("connection reset"))
        with self.assertRaises(LiddieError) as ctx:
            make_client(transport).get_payment(PAYMENT_ID)
        self.assertNotIn(KEY, str(ctx.exception))

    def test_should_encode_list_filters(self):
        transport = FakeTransport((200, {"items": [], "total": 0}))
        make_client(transport).list_payments(status="FINISHED", q="order&x=1", from_="2026-12-01", currency=None)
        url = transport.requests[0].full_url
        self.assertIn("status=FINISHED", url)
        self.assertIn("q=order%26x%3D1", url)
        self.assertIn("from=2026-12-01", url)
        self.assertNotIn("currency", url)

    def test_should_refuse_simulation_in_production(self):
        with self.assertRaises(LiddieError):
            LiddieClient("lid_live_0123456789abcdef", "production", transport=FakeTransport()).simulate_payment(PAYMENT_ID, "paid")

    def test_should_only_build_same_origin_checkout_links(self):
        client = make_client(FakeTransport())
        self.assertEqual(client.checkout_url("/i/abc123"), "https://sandbox.liddie.io/i/abc123")
        for hostile in ("https://evil.example/i/x", "//evil.example/i/x", "/\\evil.example", "i/x", "", None, "/i/x\n", "/i/ x"):
            with self.subTest(hostile=hostile):
                self.assertIsNone(client.checkout_url(hostile))


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/captured")
            self.end_headers()
            return
        if self.path == "/captured":
            self.server.captured.append(self.headers.get("Authorization"))
        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"path": self.path}).encode())

    def log_message(self, *args):
        pass


class RealTransportTest(unittest.TestCase):
    """Exercise the real urllib transport against a local HTTP server."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.captured = []
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _request(self, path):
        request = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer secret"})
        return _default_transport(request, 5)

    def test_should_return_status_and_body_for_success_and_errors(self):
        self.assertEqual(self._request("/ok")[0], 200)
        status, body = self._request("/missing")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"path": "/missing"})

    def test_should_never_follow_a_redirect_with_the_authorization_header(self):
        status, _ = self._request("/redirect")
        self.assertEqual(status, 302)
        self.assertEqual(self.server.captured, [])


def _label(value: object) -> str:
    """A subTest label that never fails: repr of a huge int raises ValueError."""
    if isinstance(value, int) and value.bit_length() > 64:
        return f"<int of {value.bit_length()} bits>"
    return repr(value)


if __name__ == "__main__":
    unittest.main()
