# Wallet invoice numbering infrastructure

This is a provisional format for testing. Finance must approve the legal issuer, stable issuer key, series, annual rollover, number capacity, uniqueness domain and any transition plan before production. There is no default seller or series. The allocator has no operational caller and does not finalize invoices.

## Trusted inputs

Pass an immutable `NumberingPolicy(issuer_scope=..., series=...)` from controlled internal configuration. Never derive either value from checkout input. The provisional issuer key uses 1–128 lowercase ASCII letters or digits with optional single internal hyphens. Series use 1–5 uppercase ASCII letters excluding I, L and O to reduce visual confusion. Inputs are rejected rather than normalized. Each issuer needs an approved series registry. Use a stable identifier for the same legal entity across restarts and deployments.

Use an explicit timezone-aware `issued_at` for the actual issue instant. `financial_year(issued_at)` converts to `Asia/Kolkata` using the IANA timezone database. Missing zone data must stop allocation. Never fall back to server time, the payment timestamp or the UTC date. April 1 at local midnight starts the next period. March 31 at 18:29:59.999999 UTC in 2026 belongs to 2025-2026, while 18:30:00 UTC belongs to 2026-2027. Use the same instant for allocation and persisted issuance, including when a transaction waits across midnight.

`format_invoice_number(policy, issued_at=..., counter=...)` previews a positive integer without reserving it. The full period 2026-2027 appears as 26-27. The test example `EMT/26-27/0001` uses a minimum of four digits. The complete ASCII string may occupy at most 16 characters under this provisional rule. EMT can reach 999999 and a five-letter series can reach 9999. An exhausted scope raises `OverflowError` before mutation. There is no wrapping, truncation, automatic switch or counter reset. A new financial year creates a separate row. The existing attachment helper converts the example to `EMT-26-27-0001.pdf`. Filenames cannot establish identity or authorize access.

## Transaction and concurrency

`allocate_invoice_number(db, policy, issued_at=...)` requires the issuance gate and an active caller-owned PostgreSQL transaction. Disabled issuance raises before session access. Use a session without unflushed sequence changes. The result is an immutable `InvoiceNumberAllocation(sequence_id, counter, period, invoice_number)`.

1. Validate the policy and derive the full financial year before writing.
2. Insert the scope with a zero counter using PostgreSQL ON CONFLICT DO NOTHING against the existing unique issuer, series and period constraint.
3. Read that exact row FOR UPDATE, refreshing stale session state. Under READ COMMITTED, competitors wait for the winning transaction and read its committed counter. Retry the entire transaction after a serialization failure or deadlock.
4. Validate the next formatted number before changing the row. Flush the increment while the caller retains the lock until transaction completion.

**Each call allocates again.** Committing two calls consumes two numbers. A caller rollback undoes the increment, including a new scope row. Never publish, render, email or otherwise expose an allocation before commit. A committed standalone allocation can leave a gap. The current schema cannot enforce consumption by an issued invoice.

## Future finalization boundary

Lock and validate the eligible invoice before allocating. An already issued invoice must return its stored number without another allocation. Resolve issuer, financial policy, tax and snapshot checks first. Acquire shared locks in the intent service's order when needed (purchase, invoice, existing issue event), then the sequence last. Do not hold an outbox claim lock while waiting on a purchase or invoice. Keep any multi-scope locking order deterministic.

In one transaction, allocate once and persist the sequence ID, number, same issue timestamp, complete approved snapshot and issued status. Never assign a number to a pending row. Roll back on every failure after allocation. After uncertain commit, recheck the locked invoice before retrying. Future invoice-level idempotency is essential. No finalization, worker or settlement integration is implemented here.

## Integrity review and proposed hardening

- Sequence rows are unique by issuer scope, series and full period. Invoice uniqueness covers only the pair of sequence ID and invoice number. Distinct issuer rows can generate the same displayed number. Two-digit years repeat after a century, for example 2099-2100 and 2199-2200 both display 99-00. Review issuer-specific uniqueness and any cross-issuer display requirements before approval.
- Changing an issuer key or series creates a fresh counter. Changing the format under an existing scope can mix policies. Freeze and version the approved mapping, plan migrations explicitly and monitor remaining capacity. Never create a new scope to bypass exhaustion without approval.
- The current update trigger blocks scope changes and decrements. Direct forward jumps and nonzero initial values remain possible. Foreign keys protect referenced sequences, but deleting an unreferenced row permits recreation from zero. The existing model also lacks a database guarantee that a formatted number encodes its sequence, period and issued instant.
- For separate approval, consider restricted database privileges, delete protection, controlled zero initialization and single-step advances, an issuer-aware uniqueness rule and an allocation-to-issued-invoice constraint or audit record checked at commit. Define exceptional correction and gap review procedures with finance. No schema changes are included.
