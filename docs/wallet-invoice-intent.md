# Wallet invoice intent

`create_wallet_invoice_intent(db, purchase)` is an internal SQLAlchemy service. It has no route, scheduled job, settlement hook or delivery side effects. With `WALLET_INVOICE_ISSUANCE_ENABLED=False` it returns `None` before inspecting either argument or querying the database. The other three invoice flags have no role in intent creation.

## Future caller and transaction

Only a verified **new** Razorpay settlement may call this service. A paid status alone cannot establish gateway authenticity. The caller must verify payment evidence, lock and revalidate the purchase, apply wallet and offer changes, set the settlement fields and flush them in the same transaction. Call before committing, with the same session and its persistent, unmodified purchase. Flush any pending invoice or outbox changes first. Do not invoke from historical purchase reads, webhook notifications alone, already-paid replay handling, or a backfill.

The service locks and refreshes the purchase with PostgreSQL `FOR UPDATE`, checks eligibility and returns a pending or previously recorded invoice. It flushes the invoice and issue event but never commits, rolls back or closes the session. The caller owns the whole transaction. Propagate exceptions and roll back before further work. Never continue with a failed session.

**Atomic integration will roll back wallet settlement if intent persistence fails, even when Razorpay has already captured the payment.** Recover by verifying the same purchase, order and payment again through the idempotent settlement path. Do not initiate another charge. Resolve inconsistent records before retrying. A database rollback cannot reverse an external capture.

## Snapshot

| Invoice fields | Locked purchase values |
| --- | --- |
| purchase_id, user_id | id, user_id |
| payment_provider, payment_reference, paid_at | payment_provider, provider_payment_id, paid_at |
| currency | INR |
| purchased_coins, package_bonus_coins, offer_bonus_coins | coin_amount, bonus_coins, offer_bonus_coins |
| total_credited_coins | total_coins, checked against the three components |
| original_amount | NULL for normal purchases, original_amount for offers |
| paid_amount, total_amount | amount actually charged, including any discount |

The service checks Razorpay order and payment identifiers, an aware payment timestamp, exact positive INR values and consistent offer semantics. It never reads current package prices. The caller must validate money and timestamps before database coercion since numeric scale and timezone conversion can erase evidence of bad inputs.

New invoices remain pending. Sequence, number, issue time, tax amounts, seller, buyer, place of supply, tax details, line items, components and template and financial policy versions stay NULL. Number allocation, GST policy and billing information require separate work.

## Integrity and retries

Competing attempts serialize on the purchase row. The existing unique purchase constraint and unique outbox deduplication key provide database protection. A fixed UUIDv5 namespace and the purchase UUID determine new invoice IDs. Preserve that namespace across deployments so a surviving issue event can be detected if its invoice disappears. IDs never grant authorization.

A retry compares every purchase-derived field and validates the [issue event contract](wallet-invoice-events.md). A matching existing invoice is returned at its current status. Attempts, leases, errors and publication remain untouched. Keep the issue event available for this check even after delivery. A missing or conflicting counterpart, duplicate event or snapshot mismatch raises an explicit conflict. Do not repair, requeue or reset automatically. If both records disappear, the schema cannot distinguish that loss from a first attempt. The verified new-settlement boundary prevents historical recreation.

## Deployment order

Keep all invoice gates disabled. Deploy namespace isolation to every generic outbox worker and drain old instances before enabling any producer. Prevent old builds from restarting. Deploy and verify the approved settlement integration and dedicated worker separately before activation. Preserve namespace isolation during rollback, including while unpublished invoice rows exist.
