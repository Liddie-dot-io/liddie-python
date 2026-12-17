# Liddie for Python

Accept crypto payments in Python with the [Liddie](https://liddie.io) payment API. Bitcoin, Ethereum, USDT, USDC, Solana, Tron, XRP and more: 23 cryptocurrencies, one API call to create a payment, and a signed webhook when it is paid. Works with Django, Flask, FastAPI or plain Python.

- No dependencies: only the standard library.
- Webhook verification that is constant-time, replay-protected and checked against the raw body.
- A safe fulfilment helper: never ships an order on the webhook alone, and never ships an underpaid one.
- Sandbox support, so you can simulate deposits without real funds.
- Fully typed.

Requires Python 3.11 or later. Tested on Python 3.11 to 3.15.

## Install

```bash
pip install "git+https://github.com/Liddie-dot-io/liddie-python"
```

The package installs as `liddie`. It is not on PyPI yet.

## Quickstart

```python
import os
from liddie import LiddieClient

liddie = LiddieClient(os.environ["LIDDIE_API_KEY"], "sandbox")  # lid_test_... key; "production" with lid_live_...

payment = liddie.create_payment(
    "49.90",  # FIAT amount in your display currency (USD or EUR)
    currency="USDT_TRC20",  # omit to let the payer choose a coin
    merchant_order_id="order-1042",
    idempotency_key="order-1042",  # a retry never creates a second invoice
)

print(payment["checkoutUrl"])  # send the payer here
```

`amount` is always a fiat price. The response tells you the crypto quantity to pay (`payment["amount"]`, in `payment["currency"]`) and the unique `depositAddress` for this payment.

## Receive the webhook

Configure your webhook URL and copy the signing secret in the dashboard's Webhooks section. Then verify every delivery against the **raw** request body:

```python
from liddie import verify_webhook, decide_fulfilment

verified = verify_webhook(raw_body, request_headers, os.environ["LIDDIE_WEBHOOK_SECRET"])
if not verified.ok:
    return 401

# The webhook is a notification, not proof: read the payment back with your key.
payment = liddie.get_payment(verified.payload["paymentId"])

decision = decide_fulfilment(verified.payload, payment)
# "fulfil"    settled and fully paid: ship the order
# "underpaid" money received but short: do not ship
# "review"    repeat or wrong-currency deposit: credit it, have a person decide
# "expired"   expired before it was fully paid; not final, a late deposit can still settle it
# "cancelled" cancelled
# "pending"   not final yet: wait for the next delivery
```

Where to get the raw body:

| Framework | Raw body | Headers |
|-----------|----------|---------|
| Flask | `request.get_data()` | `request.headers` |
| Django | `request.body` | `request.headers` |
| FastAPI / Starlette | `await request.body()` | `request.headers` |

Deduplicate on `verified.dedupe_key`: it is built from signed fields (payment id, event and amount received), so a replay cannot dodge it, while `verified.delivery_id` is an unsigned header. Answer `2xx` only once your work is stored; any other answer makes Liddie retry.

Match orders by the `paymentId` you stored when you created the payment, not by `merchantOrderId`: a second deposit to a settled address creates a child payment that inherits the parent's `merchantOrderId` and metadata, and the helper sends it to `review`.

`fulfil` can come from more than one delivery of the same payment (a late `payment.confirming` retried after `payment.finished`, for example), so ship on the transition to paid, once per order: `UPDATE orders SET status = 'paid' WHERE id = ? AND status <> 'paid'` and act only when a row changed. When `payment.finished` arrives and the helper still says `pending`, answer non-2xx so Liddie retries: that event is sent once.

The helpers verify the merchant **webhook** (`x-liddie-sig`). The per-payment IPN callback (`ipnCallbackUrl`) uses a different signature scheme and is not verified by this library; point it elsewhere or leave it unset.

## Examples

| File | What it shows |
|------|---------------|
| [`examples/create_payment.py`](examples/create_payment.py) | Create a payment and print the checkout link |
| [`examples/webhook_server.py`](examples/webhook_server.py) | A complete webhook receiver: raw body, signature, dedupe, read-back, fulfilment |
| [`examples/sandbox_flow.py`](examples/sandbox_flow.py) | Create, simulate a deposit and poll until settled, end to end in the sandbox |

From a clone of this repository, install it first, then run any example with your sandbox key:

```bash
python -m pip install -e .
LIDDIE_API_KEY=lid_test_... python examples/sandbox_flow.py
```

## API

| Method | Endpoint | Key scope |
|--------|----------|-----------|
| `create_payment(amount, **options)` | `POST /api/v1/payments` | `payments:create` |
| `get_payment(payment_id)` | `GET /api/v1/payments/:id` | `payments:read` |
| `list_payments(**filters)` | `GET /api/v1/payments` | `payments:read` |
| `cancel_payment(payment_id)` | `POST /api/v1/payments/:id/cancel` | `payments:cancel` |
| `simulate_payment(payment_id, scenario)` | `POST /api/v1/sandbox/payments/:id/simulate` (sandbox only) | `payments:create` |

Errors are raised as `LiddieError`, with `status` (HTTP), `code` (when the API sends one) and the message. The client retries `429`, `502`, `503`, `504` and network errors on reads and on payment creation (which is idempotent), with backoff. Amounts are checked before any request: at most 12 integer digits, 8 decimals and 15 significant digits, so a float with arithmetic noise such as `0.1 + 0.2` is refused instead of silently rounded; round prices to cents first. It never follows redirects, so your key is only ever sent to Liddie, and the key is masked in `repr()` and error reports.

Withdrawals, mass payouts and API key management are deliberately not available with an API key; they live in the dashboard, behind two-factor authentication.

Sandbox scenarios for `simulate_payment`: `paid`, `partial`, `underpaid`, `overpaid`, `expire`, `cancel`, `wrong_currency`, `repeat_deposit`, `aml_flag`.

## Environments

| Environment | API | Hosted checkout | Key prefix |
|-------------|-----|-----------------|------------|
| `sandbox` | `https://sandbox.liddie.io` | `https://sandbox.liddie.io` | `lid_test_` |
| `production` | `https://api.liddie.io` | `https://dash.liddie.io` | `lid_live_` |

## Tests

```bash
python -m pip install -e ".[dev]"
ruff check . && ruff format --check .
mypy
python -m unittest discover -s tests -t .
```

## Documentation

Full API reference: [docs.liddie.io](https://docs.liddie.io).

## Security

Report vulnerabilities to security@liddie.io. Please do not open a public issue. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
