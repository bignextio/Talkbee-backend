# Wallet payment verification

## Mobile checkout

Keep the purchase ID, Razorpay order ID, payment ID and original Checkout signature together.
Submit these values to `POST /api/v1/wallet/purchase/verify` under the original user's authentication.
Never log the signature. Only a successful paid response confirms credit.

On HTTP 503 keep the purchase pending in the UI and retry verification later with the same
values. Do not start another purchase, open Checkout again or replace the order. A timeout
can leave the result uncertain. Repeating verification safely reads a matching paid receipt.
The server performs one fetch per new settlement attempt. Frontend retry timing and release
compatibility need separate review.

On HTTP 400 check the original signed identifiers. On HTTP 404 verify the signed-in account
and purchase. On HTTP 409 stop automated attempts and refer the payment for reconciliation.
Do not initiate a replacement charge.

## Webhook operations

The webhook validates the signature over the exact received bytes. Signed unrelated events
return 200 ignored. Complete payment.captured and order.paid events must agree with the
stored purchase. A signed snapshot alone cannot authorize a credit.

| HTTP | Meaning | Action |
| --- | --- | --- |
| 200 ok | Committed or matching paid receipt | No further credit |
| 400 | Invalid signature or malformed or contradictory event | Investigate signing configuration and inspect the event in the provider dashboard |
| 409 | Payment conflict, refund, ineligible purchase or incomplete settled identity | Reconcile manually |
| 503 | Missing required fields or purchase, delayed capture, unavailable provider or database, or unreadable provider response | Allow redelivery and investigate persistent failures |

Razorpay may retry **all** non-2xx responses, including permanent failures.
Monitor failed deliveries and resolve them before retries expire. Use the provider dashboard
and authorized internal purchase and ledger records to compare order and payment identity,
owner, INR amount, capture state, refunds and both ledger keys. Escalate discrepancies and
legacy paid rows to the financial operations owner. Do not change payment IDs, mark a
purchase failed, reverse credits, issue invoices or create replacement charges automatically.

## Settlement boundary

Release the read transaction before retrieving the current payment. Compare the stored
discounted amount in exact paise, lock and refresh the purchase, then lock the wallet and
convert any personalized offer in the same transaction. Preserve the unique payment ID
constraint and existing ledger keys. A matching paid replay reads the existing wallet without
fetching again and cannot establish the current refund status.

A refund can occur after the fetch or after settlement. Reconciliation of later refunds and
credit notes requires separate financial policy. PostgreSQL concurrency testing must cover
mobile/webhook races, duplicate payment IDs, competing wallet debits and offer lock ordering.
Invoice creation, PDF rendering and email delivery remain outside these routes.
