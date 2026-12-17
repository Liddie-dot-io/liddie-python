import unittest

from liddie import decide_fulfilment

SETTLED = {"status": "FINISHED", "amount": 100, "amountPaid": 100}


class DecideFulfilmentTest(unittest.TestCase):
    def test_should_fulfil_a_settled_payment_reported_as_not_underpaid(self):
        self.assertEqual(decide_fulfilment({"underpaid": False, "amountPaid": 100}, SETTLED), "fulfil")
        self.assertEqual(decide_fulfilment({"underpaid": False, "amountPaid": 100}, {**SETTLED, "status": "SWEPT"}), "fulfil")

    def test_should_not_ship_a_settled_underpayment(self):
        self.assertEqual(decide_fulfilment({"underpaid": True, "amountPaid": 60}, {**SETTLED, "amountPaid": 60}), "underpaid")

    def test_should_treat_a_missing_or_non_boolean_flag_as_underpaid(self):
        for flag in ({}, {"underpaid": "false"}, {"underpaid": 0}, {"underpaid": None}):
            with self.subTest(flag=flag):
                self.assertEqual(decide_fulfilment({**flag, "amountPaid": 100}, SETTLED), "underpaid")

    def test_should_wait_when_the_webhook_describes_an_older_amount(self):
        self.assertEqual(decide_fulfilment({"underpaid": False, "amountPaid": 50}, SETTLED), "pending")

    def test_should_never_fulfil_while_the_api_says_it_is_not_settled(self):
        for status in ("WAITING", "CONFIRMING", "CONFIRMED", "PARTIALLY_PAID", "SWEEP_QUEUED", "SWEEPING", "SENDING", ""):
            with self.subTest(status=status):
                self.assertEqual(decide_fulfilment({"underpaid": False, "amountPaid": 100}, {**SETTLED, "status": status}), "pending")

    def test_should_report_terminal_non_success_as_failed(self):
        for status in ("EXPIRED", "CANCELLED", "FAILED"):
            with self.subTest(status=status):
                self.assertEqual(decide_fulfilment({"underpaid": False, "amountPaid": 0}, {"status": status, "amountPaid": 0}), "failed")

    def test_should_be_safe_with_missing_inputs(self):
        self.assertEqual(decide_fulfilment(None, None), "pending")
        self.assertEqual(decide_fulfilment(None, SETTLED), "pending")


if __name__ == "__main__":
    unittest.main()
