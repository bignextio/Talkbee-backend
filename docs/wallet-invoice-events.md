# Wallet invoice outbox ownership

The entire `wallet.invoice.` prefix belongs to the dedicated invoice processing path, including unrecognized future event types. There is no operational producer or consumer in this step. Leave reserved rows unpublished until an authorized invoice worker handles them. The generic worker excludes the prefix from claims, dispatch and acknowledgements independently of feature flags. The account deletion email worker continues to own only `account_deletion.email.`.

## Issue event

For invoice UUID `abcdef01-1234-4abc-8123-0123456789ab`, the outbox fields are

| Field | Required value |
| --- | --- |
| event_type | `wallet.invoice.issue` |
| aggregate_id | The invoice UUID `abcdef01-1234-4abc-8123-0123456789ab` |
| payload | `{"invoice_id":"abcdef01-1234-4abc-8123-0123456789ab"}` |
| deduplication_key | `wallet.invoice.issue:abcdef01-1234-4abc-8123-0123456789ab` |

Use `invoice_issue_deduplication_key` and `validate_invoice_event` from `app.services.wallet_invoice_events`. The existing outbox unique constraint protects the deterministic key. Each invoice retains the same key across retries. The payload allows exactly one canonical lowercase, hyphenated UUID string. Keep personal, billing, tax, payment and document data out of the event. Validation rejects unknown types, mismatched identities, invalid keys and extra fields.

## Deployment order

1. Keep invoice production disabled. Deploy the generic worker with namespace isolation to every worker pool.
2. Drain and stop all older instances, including in-flight claims. Verify that autoscaling and restarts cannot launch the old build. Older workers can acknowledge unknown invoice events without processing them.
3. Only after this rollout and separate approval for invoice processing may a future producer be enabled. If rollback is necessary, disable production first and keep the exclusion in place while any reserved rows remain.

The contract introduces no settlement hooks, invoice creation, rendering or delivery.
