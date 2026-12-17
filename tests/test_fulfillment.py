import unittest

from liddie import decide_fulfilment

PAYMENT_ID = "6a0000000000000000000001"
SETTLED = {"_id": PAYMENT_ID, "status": "FINISHED", "amount": 100, "amountPaid": 100}
PAID = {"paymentId": PAYMENT_ID, "underpaid": False, "amountPaid": 100}


class DecideFulfilmentTest(unittest.TestCase):
    def test_should_fulfil_a_settled_payment_reported_as_not_underpaid(self):
        self.assertEqual(decide_fulfilment(PAID, SETTLED), "fulfil")
        self.assertEqual(decide_fulfilment({**PAID, "amountPaid": 100.0}, {**SETTLED, "status": "SWEPT"}), "fulfil")

    def test_should_not_ship_a_settled_underpayment(self):
        self.assertEqual(decide_fulfilment({**PAID, "underpaid": True, "amountPaid": 60}, {**SETTLED, "amountPaid": 60}), "underpaid")

    def test_should_send_a_repeat_deposit_to_review(self):
        child = {**SETTLED, "amount": 5, "amountPaid": 5, "parentPaymentId": "6a0000000000000000000009"}
        self.assertEqual(decide_fulfilment({**PAID, "amountPaid": 5, "repeatDeposit": True}, child), "review")
        self.assertEqual(decide_fulfilment({**PAID, "amountPaid": 5}, child), "review")
        self.assertEqual(decide_fulfilment({**PAID, "repeatDeposit": True}, SETTLED), "review")

    def test_should_send_an_accepted_wrong_currency_deposit_to_review(self):
        self.assertEqual(decide_fulfilment({**PAID, "crossChainProcessed": True}, SETTLED), "review")
        self.assertEqual(decide_fulfilment(PAID, {**SETTLED, "crossChainProcessed": True}), "review")

    def test_should_send_a_webhook_for_another_payment_to_review(self):
        self.assertEqual(decide_fulfilment({**PAID, "paymentId": "6a0000000000000000000002"}, SETTLED), "review")
        self.assertEqual(decide_fulfilment({k: v for k, v in PAID.items() if k != "paymentId"}, SETTLED), "review")

    def test_should_treat_a_missing_or_non_boolean_flag_as_underpaid(self):
        for flag in ({"underpaid": "false"}, {"underpaid": 0}, {"underpaid": None}):
            with self.subTest(flag=flag):
                self.assertEqual(decide_fulfilment({**PAID, **flag}, SETTLED), "underpaid")
        self.assertEqual(decide_fulfilment({k: v for k, v in PAID.items() if k != "underpaid"}, SETTLED), "underpaid")

    def test_should_wait_when_amounts_differ_or_are_not_numbers(self):
        for paid in (50, "100", None, True, [], float("nan")):
            with self.subTest(paid=paid):
                self.assertEqual(
                    decide_fulfilment({**PAID, "amountPaid": paid}, {**SETTLED, "amountPaid": paid if paid != 50 else 100}), "pending"
                )

    def test_should_send_a_finished_delivery_with_another_amount_to_review(self):
        self.assertEqual(decide_fulfilment({**PAID, "event": "payment.finished", "amountPaid": 90}, SETTLED), "review")
        self.assertEqual(decide_fulfilment({**PAID, "event": "payment.partially_paid", "amountPaid": 90}, SETTLED), "pending")

    def test_should_require_a_string_payment_id_on_both_sides(self):
        no_ids = {k: v for k, v in SETTLED.items() if k != "_id"}
        self.assertEqual(decide_fulfilment({k: v for k, v in PAID.items() if k != "paymentId"}, no_ids), "review")

    def test_should_never_fulfil_while_the_api_says_it_is_not_settled(self):
        for status in (
            "WAITING",
            "CONFIRMING",
            "CONFIRMED",
            "PARTIALLY_PAID",
            "SWEEP_QUEUED",
            "SWEEPING",
            "SENDING",
            "",
            "finished",
            None,
            ["FINISHED"],
        ):
            with self.subTest(status=status):
                self.assertEqual(decide_fulfilment(PAID, {**SETTLED, "status": status}), "pending")

    def test_should_distinguish_expired_from_cancelled(self):
        self.assertEqual(decide_fulfilment(PAID, {**SETTLED, "status": "EXPIRED"}), "expired")
        self.assertEqual(decide_fulfilment(PAID, {**SETTLED, "status": "CANCELLED"}), "cancelled")
        self.assertEqual(decide_fulfilment(PAID, {**SETTLED, "status": "FAILED"}), "cancelled")

    def test_should_be_safe_with_missing_inputs(self):
        self.assertEqual(decide_fulfilment(None, None), "pending")
        self.assertEqual(decide_fulfilment(None, SETTLED), "review")


if __name__ == "__main__":
    unittest.main()
