"""End-to-end in the sandbox: create a payment, simulate the deposit, poll until settled.

    LIDDIE_API_KEY=lid_test_... python examples/sandbox_flow.py

The sandbox runs the production code over a simulated chain; nothing here moves real funds.
"""

import os
import time

from liddie import FAILED_STATUSES, SETTLED_STATUSES, LiddieClient


def main() -> None:
    liddie = LiddieClient(os.environ.get("LIDDIE_API_KEY", ""), "sandbox")

    payment = liddie.create_payment(25, currency="USDT_TRC20", merchant_order_id=f"sandbox-{int(time.time())}")
    print(f"Created {payment['paymentId']}: pay {payment.get('amount')} {payment.get('currency')}")
    print(f"Checkout: {payment['checkoutUrl']}")

    simulation = liddie.simulate_payment(payment["paymentId"], "paid")
    print(f"Simulated deposit: {simulation.get('status')}")

    deadline = time.monotonic() + 60
    while True:
        current = liddie.get_payment(payment["paymentId"])
        status = current.get("status")
        print(f"Status: {status}")
        if status in SETTLED_STATUSES:
            print(f"Settled. Credited {current.get('netAmount')} {current.get('currency')} (basis: {current.get('basis')})")
            return
        if status in FAILED_STATUSES:
            print("Payment ended without settlement")
            return
        if time.monotonic() > deadline:
            print("Still not settled after 60 s; check the dashboard")
            return
        time.sleep(3)


if __name__ == "__main__":
    main()
