# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-16

### Added

- Client for the payments API: create (always idempotent), read, list and cancel a payment, and simulate a deposit in the sandbox.
- Webhook verification: constant-time HMAC-SHA256 over the raw body, a five-minute replay window, the event taken from the signed body, and a deduplication key built only from signed fields.
- Fulfilment helper with six verdicts: `fulfil`, `underpaid`, `review` (repeat or wrong-currency deposits), `expired`, `cancelled` and `pending`.
- Safe defaults: HTTPS only, no redirects, request timeouts, retries only for idempotent calls, strict validation of keys, amounts and payment ids, same-origin checkout links, and an API key kept out of dumps and error reports.
- Runnable examples for creating a payment, a complete webhook receiver and an end-to-end sandbox flow.
