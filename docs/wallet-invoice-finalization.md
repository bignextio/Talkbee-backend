# Standalone wallet invoice finalization

This internal service consumes an existing invoice intent. It has no route, payment settlement hook, scheduler or worker. All four application gates remain off. Only isolated synthetic tests exercise issuance. The implemented numbering, tax and issuer inputs do not constitute production or legal approval.

## Caller contract

Call `finalize_wallet_invoice(db, invoice_id, inputs, resolve_review=False)` with the existing invoice UUID. Supply a trusted `FinalizationInputs` for new issuance or explicit review resolution. Only an authorized internal review resolver may set the keyword argument `resolve_review=True`. Never bind this switch or the policy to a public request. Authorization, audit history and approval workflow are future work.

- Bind the trusted purchase and user UUIDs to the locked invoice. Provide the historical package description from a trusted source. Do not read live package prices or accept monetary inputs.
- Provide the [financial policy](wallet-invoice-financial-policy.md) including seller, buyer billing data, independently determined place of supply and an explicit template version. Only v1 is supported. Complete policy and party inputs may be validated models or internal dictionaries. The existing strict financial types require Decimal values and immutable tuples.
- Provide the [numbering policy](wallet-invoice-numbering.md) and an independently approved `IssuerRegistration(issuer_scope, seller_gstin)`. Both identifiers must agree exactly with the numbering scope and financial seller. Supply this binding from a controlled registry, never by echoing untrusted input. Syntax and equality checks do not establish registration or authority. No registry or production policy is included.
- Provide an aware issue instant at or after payment. The same UTC instant is persisted and supplied to the India financial-year calculation. It is never taken from a server clock or implicitly substituted with payment time.

A paid row is not proof of capture. The upstream producer must have authenticated and settled the payment and created the [intent](wallet-invoice-intent.md) atomically. This service verifies persisted eligibility, Razorpay identifier syntax, settlement consistency and the [event contract](wallet-invoice-events.md). It does not call a gateway. The invoice stores the payment ID but has no independent copy of the order ID. A replacement syntactically valid order ID cannot be detected from this invoice alone.

A refunded purchase fails the paid-settlement check, including a refund recorded before finalization. Do not issue, reconstruct a historical intent or infer a refund policy. A refund recorded after issuance also prevents this service from confirming a paid replay. Preserve the issued history for separate reconciliation. External refunds that have not reached the purchase row are outside this check. Finance must decide refund timing, partial refunds and credit notes.

## Transaction and locks

Use a healthy caller-controlled PostgreSQL session on one bind with autocommit disabled. Flush relevant ORM changes first. The service rejects new, dirty or deleted purchase, invoice, outbox, document or sequence objects, suppresses autoflush and flushes only its own updates. It never commits, rolls back or closes a session.

1. Read the purchase ID by invoice UUID without a lock. Lock and refresh the purchase first, then lock and refresh the invoice and check the association again.
2. Compare every intent financial field with the validated purchase, including owner, payment, date, INR, paid and original amounts and the full coin breakdown. Lock and validate the unique issue event by aggregate/type and deduplication key. Lock an existing document if present. No event acknowledgement, lease or attempt changes occur. A future worker must release claim locks before entering this transaction.
3. Validate the lifecycle state. Reject a partial issuance, unexpected document or failed invoice. Validate the policy, billing, issuer binding, financial calculations, JSON projections and available presentation fields before taking a number.
4. Allocate under the sequence lock last. Flush the complete issued invoice, then one pending document. Refresh and verify the writes. The invoice lock serializes competing calls. Database uniqueness protects purchase, sequence/number and document identity. Different invoices in the same scope serialize on the sequence counter.
5. Commit only a successful intended outcome. **On any exception roll back the entire transaction**, including when SQLAlchemy still reports an active transaction. A failure after allocation can otherwise commit an unused number or incomplete history. After a deadlock, serialization failure or uncertain commit, retry from a fresh transaction using the same invoice UUID. Never retry the allocator independently. Never expose the result externally before commit.

## Outcomes and failures

The frozen result includes outcome, invoice ID, optional number and document ID, and an optional sanitized reason.

| Current state or condition | Result and writes |
| --- | --- |
| Issuance disabled | `disabled` before session access |
| Pending, business inputs missing or unsupported | `review_required` with status change only |
| Review required, ordinary retry | `review_required` with resolution_required, even if current data is complete |
| Explicit review resolution with incomplete inputs | Stays in review with no allocation |
| Eligible pending or explicitly resolved review | `issued` and one pending document intent |
| Already issued | `already_issued` using stored history, no allocation or writes |
| Failed, inconsistent history or unavailable settlement | Typed conflict, caller rolls back |

No reason column is added. The caller can consume the coarse review reason at return time. An invalid timestamp, wrong request binding, issuer mismatch, allocation failure, database failure or programming error is not a review transition. Failures use `InvalidInvocation`, `IntegrityConflict`, `AllocationFailure`, `PersistenceFailure` or the base `FinalizationError`. Do not log input dictionaries, ORM objects, SQL parameters, session exceptions or traceback locals. No service-level billing or payment logging is required.

## Issued history and remaining work

The six JSONB values come directly from the financial projection. Replay rebuilds the financial inputs from stored JSON and verified settlement values, checking exact component allocation, totals, versions, sequence period, formatted number, counter range and matching document. It ignores current caller policies and billing. The seller GSTIN and sequence scope are retained on their respective records. Historical approval of the pairing requires an external versioned audit trail. Preserve compatible historical calculators and templates before changing policy versions.

The document starts pending with the invoice template and no artifact metadata. A valid later document lifecycle is preserved. Missing or conflicting history is never repaired. No PDF is rendered and no storage, email or new event is created. Amounts in words, branding, document language, rendering, delivery, authorization and review audit require future work. The current financial service excludes zero-rate arithmetic from tax-invoice presentation. Production requires finance approval of the complete policy, numbering and issuer mapping, trusted billing collection, timing and refund decisions, dedicated worker integration and the existing generic-worker rollout safeguards. Dev1 approval remains required before merge or deployment.
