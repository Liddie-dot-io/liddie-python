import hashlib
import hmac
import json
import unittest
from pathlib import Path

from liddie import verify_webhook

SECRET = "a" * 64
NOW = 1_800_000_000
BODY = json.dumps({"event": "payment.finished", "paymentId": "6a0000000000000000000001", "underpaid": False}).encode()


def sign(body: bytes, ts: int = NOW, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


def headers_for(body: bytes, **overrides):
    headers = {
        "x-liddie-sig": sign(body),
        "x-liddie-timestamp": str(NOW),
        "x-liddie-event": "payment.finished",
        "x-liddie-delivery-id": "6a0000000000000000000001:payment.finished",
    }
    for name, value in overrides.items():
        key = name.replace("_", "-")
        if value is None:
            headers.pop(key, None)
        else:
            headers[key] = value
    return headers


class VerifyWebhookTest(unittest.TestCase):
    def test_should_accept_a_correctly_signed_fresh_delivery(self):
        result = verify_webhook(BODY, headers_for(BODY), SECRET, now=NOW)
        self.assertTrue(result.ok)
        self.assertEqual(result.event, "payment.finished")
        self.assertEqual(result.delivery_id, "6a0000000000000000000001:payment.finished")
        self.assertIs(result.payload["underpaid"], False)

    def test_should_match_headers_case_insensitively(self):
        headers = {k.upper(): v for k, v in headers_for(BODY).items()}
        self.assertTrue(verify_webhook(BODY, headers, SECRET, now=NOW).ok)

    def test_should_accept_an_upper_case_hex_signature(self):
        headers = headers_for(BODY, x_liddie_sig=sign(BODY).upper())
        self.assertTrue(verify_webhook(BODY, headers, SECRET, now=NOW).ok)

    def test_should_reject_a_body_modified_after_signing(self):
        tampered = BODY.replace(b'"underpaid": false', b'"underpaid": true')
        result = verify_webhook(tampered, headers_for(BODY), SECRET, now=NOW)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "signature mismatch")

    def test_should_reject_a_signature_made_with_another_secret(self):
        headers = headers_for(BODY, x_liddie_sig=sign(BODY, secret="b" * 64))
        self.assertFalse(verify_webhook(BODY, headers, SECRET, now=NOW).ok)

    def test_should_reject_a_replay_outside_the_window(self):
        self.assertEqual(verify_webhook(BODY, headers_for(BODY), SECRET, now=NOW + 301).reason, "timestamp outside tolerance")
        self.assertEqual(verify_webhook(BODY, headers_for(BODY), SECRET, now=NOW - 301).reason, "timestamp outside tolerance")

    def test_should_accept_the_edge_of_the_window(self):
        self.assertTrue(verify_webhook(BODY, headers_for(BODY), SECRET, now=NOW + 300).ok)

    def test_should_reject_a_timestamp_swapped_without_re_signing(self):
        headers = headers_for(BODY, x_liddie_timestamp=str(NOW + 10))
        self.assertFalse(verify_webhook(BODY, headers, SECRET, now=NOW).ok)

    def test_should_reject_bad_timestamps(self):
        for value in (None, "abc", "-5", "1.5", "1e9", " 1800000000", "١٢"):
            with self.subTest(value=value):
                self.assertFalse(verify_webhook(BODY, headers_for(BODY, x_liddie_timestamp=value), SECRET, now=NOW).ok)

    def test_should_reject_bad_signatures_without_raising(self):
        for value in (None, "abcd", "z" * 64, "a" * 66, "a" * 63 + "١"):
            with self.subTest(value=value):
                self.assertFalse(verify_webhook(BODY, headers_for(BODY, x_liddie_sig=value), SECRET, now=NOW).ok)

    def test_should_reject_a_re_serialized_body(self):
        reserialized = json.dumps(json.loads(BODY), indent=2).encode()
        self.assertFalse(verify_webhook(reserialized, headers_for(BODY), SECRET, now=NOW).ok)

    def test_should_reject_a_str_or_dict_instead_of_raw_bytes(self):
        self.assertFalse(verify_webhook(BODY.decode(), headers_for(BODY), SECRET, now=NOW).ok)  # type: ignore[arg-type]
        self.assertFalse(verify_webhook(json.loads(BODY), headers_for(BODY), SECRET, now=NOW).ok)  # type: ignore[arg-type]

    def test_should_take_the_event_from_the_signed_body_and_reject_a_mismatching_header(self):
        self.assertEqual(verify_webhook(BODY, headers_for(BODY, x_liddie_event=None), SECRET, now=NOW).event, "payment.finished")
        result = verify_webhook(BODY, headers_for(BODY, x_liddie_event="payment.confirming"), SECRET, now=NOW)
        self.assertFalse(result.ok)

    def test_should_build_the_dedupe_key_from_signed_fields_only(self):
        a = verify_webhook(BODY, headers_for(BODY), SECRET, now=NOW)
        b = verify_webhook(BODY, headers_for(BODY, x_liddie_delivery_id="attacker-fresh"), SECRET, now=NOW)
        self.assertEqual(a.dedupe_key, b.dedupe_key)
        self.assertNotEqual(a.delivery_id, b.delivery_id)

    def test_should_reject_a_signed_body_without_event_or_payment_id(self):
        body = json.dumps({"event": "payment.finished"}).encode()
        self.assertFalse(verify_webhook(body, headers_for(body, x_liddie_sig=sign(body)), SECRET, now=NOW).ok)

    def test_should_survive_hostile_header_containers_and_deep_json(self):
        for headers in (None, 42, "x", []):
            with self.subTest(headers=headers):
                self.assertFalse(verify_webhook(BODY, headers, SECRET, now=NOW).ok)  # type: ignore[arg-type]
        deep = b"[" * 100_000 + b"]" * 100_000
        self.assertFalse(verify_webhook(deep, headers_for(deep, x_liddie_sig=sign(deep)), SECRET, now=NOW).ok)

    def test_should_accept_list_valued_header_bags(self):
        headers = {k: [v] for k, v in headers_for(BODY).items()}
        self.assertTrue(verify_webhook(BODY, headers, SECRET, now=NOW).ok)  # type: ignore[arg-type]

    def test_should_reject_an_empty_secret(self):
        self.assertFalse(verify_webhook(BODY, headers_for(BODY), "", now=NOW).ok)

    def test_should_reject_a_signed_body_that_is_not_a_json_object(self):
        body = b"[1,2,3]"
        self.assertFalse(verify_webhook(body, headers_for(body, x_liddie_sig=sign(body)), SECRET, now=NOW).ok)


class ReferenceVectorTest(unittest.TestCase):
    def test_should_accept_the_delivery_signed_by_the_liddie_backend(self):
        vector = json.loads((Path(__file__).parent / "fixtures" / "reference-webhook.json").read_text(encoding="utf-8"))
        headers = {"x-liddie-sig": vector["signature"], "x-liddie-timestamp": vector["timestamp"], "x-liddie-delivery-id": "ref:1"}
        result = verify_webhook(vector["body"].encode("utf-8"), headers, vector["secret"], now=int(vector["timestamp"]))
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["metadata"]["note"], "ünïcode ✓")


if __name__ == "__main__":
    unittest.main()
