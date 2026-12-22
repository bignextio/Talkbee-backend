# Wallet invoice issuance worker

This module is dormant. It registers no process, scheduler or startup hook.
With WALLET_INVOICE_ISSUANCE_ENABLED off, polling returns an empty tuple and
processing an existing claim returns DISABLED without opening a session.
A disabled worker leaves an outstanding lease recoverable on expiry.

## Contract

A trusted internal caller supplies a synchronous resolver to
`run_once(resolver, limit=1)`. It processes a single bounded batch sequentially.
`claim_batch(limit)` and `process_claim(claim, resolver)` expose the two phases.
Only pass claims returned by a committed poll. Claims are internal capabilities.
Use small batches so later items have enough lease time. A caller must back off
on WorkerUnavailable or UNCONFIRMED and inspect durable state before intervening.

The resolver runs without worker locks for pending invoices only. It receives
invoice, purchase and user UUIDs. Return trusted FinalizationInputs bound to the
purchase and user, or None for confirmed missing business facts. Raise
RetryableResolutionError on temporary unavailability. Keep resolution read-only,
bounded and safe to repeat. Never guess seller, tax, address, place, registration,
series or template policy. No production resolver is supplied.

## Transactions and fencing

1. In transactional PostgreSQL, select 1–16 due unpublished exact
   `wallet.invoice.issue` rows ordered by available_at and id using
   FOR UPDATE SKIP LOCKED. Increment attempts and move available_at to a
   five-minute lease using the database clock. Commit before returning claims.
2. Read and validate routing and identity without locks, then close that session.
   A preflight read cannot authorize writes.
3. In a fresh transaction the finalizer locks purchase, invoice, issue event and
   document in that order. Its optional guard examines the validated locked
   event before any review change or sequence allocation. It checks type,
   event and invoice IDs, unpublished state, eligible error, attempts, failure
   count, exact deadline and PostgreSQL clock_timestamp(). This clock advances
   across lock waits. The sequence lock comes last.
4. Keep the event locked through the conditional acknowledgement. The update
   checks identity, ownership and expiry again. Zero matches abort the entire
   transaction. The lock prevents reclamation between this check and commit.
   A lease can expire during work, but a failed check rolls back the number,
   invoice, document and acknowledgement together. Each item commits separately.

ISSUED includes exactly one pending document. ALREADY_ISSUED requires validated
history and allocates nothing. REVIEW_REQUIRED and its acknowledgement commit
together, including for already reviewed invoices. Future authorized review
resolution must independently verify corrected facts and use the explicit
review-resolution service path with an audit trail. Never replay a published
event to clear review. No such workflow ships here.

## Recovery and holds

Execution can repeat. Transactional persistence, historical validation and
unique constraints protect committed invoice effects. The dedicated worker
must retain exclusive ownership of this namespace. Never reset attempts or
rewrite lease tokens while workers may be active. No additional column is needed
under these conditions.

After rollback, a separate transaction locks only the event and checks the
same fence. Stale workers leave it untouched. Persistence and temporary resolver
failures increment delivery_failures and set invoice_retry_persistence with
delays of 15, 30, 60 and 120 seconds. Failure five or a retry at claim ten sets
invoice_hold_exhausted. Integrity, input, allocation and unexpected failures
are held immediately using invoice_hold_integrity, invoice_hold_input,
invoice_hold_allocation or invoice_hold_unexpected. Only null and the known
retry code are eligible. Unknown codes fail closed.

Monitor unpublished issue events with non-retry errors, five or more failures,
invalid counters or ten attempts past the deadline. This last condition bounds
repeated crashes even when failure recording is impossible. Preserve the event
and investigate invoice, purchase and sequence history. Stop and drain workers
before any separately authorized repair. No automatic hold release, deletion or
counter reset is provided. An unconfirmed transaction can have committed.
Recheck publication and history before taking action.

Use only event IDs, status and sanitized codes for telemetry. Keep payloads,
customer details, credentials and raw exceptions out of logs. Deployment still
requires approved financial policy, authorized review and repair procedures,
monitoring, scheduling and operational timeout configuration. Rendering,
delivery, storage and payment processing are outside this worker.
