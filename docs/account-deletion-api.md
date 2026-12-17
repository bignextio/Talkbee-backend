# Account Deletion and Recovery API

## 1. Overview

The Emotalker backend supports account deletion with a 30-day
recovery period.

The feature allows users to:

- Request account deletion.
- Provide a deletion reason and optional feedback.
- Check their account deletion status.
- Recover their account before the recovery deadline.
- Receive account lifecycle email notifications when enabled.

Accounts that are not recovered within the recovery period are
automatically soft-deleted by a background worker.

Soft deletion retains existing database records. It does not
physically erase the user's historical data.

## 2. Account lifecycle

The deletion lifecycle supports the following statuses:

| Status | Description |
| --- | --- |
| active | No pending account deletion request. |
| pending_deletion | Deletion requested and recovery period remains open. |
| recovery_expired | Recovery deadline passed; recovery is no longer available. |
| deleted | Account soft deletion completed. |

The lifecycle is:

1. The authenticated user requests deletion.
2. The backend establishes a 30-day recovery deadline.
3. Existing authentication sessions are invalidated.
4. Normal application access is restricted.
5. The user may verify their Google identity and recover the account
   before the deadline.
6. Successful recovery requires a fresh application login.
7. If the deadline expires, the background worker finalizes soft deletion.

Repeated deletion requests do not extend the existing deadline.

The recovery deadline is authoritative. Recovery is not permitted
after expiry, even if the background worker has not yet finalized
the account.

## 3. API endpoints

Base path:

    /api/v1/account

| Method | Endpoint | Authentication |
| --- | --- | --- |
| POST | /send-deletion-otp | Application access token |
| POST | /verify-deletion-otp | Application access token |
| POST | /delete-request | Application access token and single-use deletion authorization |
| GET | /deletion-status | Application access token |
| POST | /recovery-status | Google ID token in request body |
| POST | /cancel-deletion | Recovery token in request body |

All successful responses contain:

- success
- message
- data

Response messages support localization through Accept-Language.

### Website deletion (emotalker.com)

For people who no longer have the app. No access token; the account is
identified by an emailed 6-digit code. Base path `/api/v1/account-deletion`.
It uses the same OTP store, email and 30-day scheduled deletion as the app
endpoints above (`request_account_deletion`), with reason `other`.

| Method | Endpoint | Body | Replies |
| --- | --- | --- | --- |
| POST | /request | `{"email"}` | 202 `{"status":"sent_if_exists","resend_after":60}` for every valid email; 422 `{"error":"invalid_email"}` |
| POST | /confirm | `{"email","code"}` | 200 `{"success":true,"status":"deleted","scheduled_deletion_at","recovery_days":30}`; 400 `{"error":"invalid_or_expired","attempts_left":n}`; 409 `{"error":"active_call"}`; 422 `{"error":"invalid_request"}` |

Both can return 429 `{"error":"rate_limited","retry_after":n}` with a
`Retry-After` header, and 503 `{"error":"unavailable"}` when Resend, Redis or
`ACCOUNT_DELETION_OTP_SECRET` is not configured.

- The reply and its timing do not depend on whether the account exists: the
  code is sent in a background task.
- Limits (Redis): 10 requests per hour per IP, 3 per hour per email, one per
  minute per email; 20 confirms per hour per IP; 5 code attempts per code,
  counted per email so `attempts_left` is the same for unknown emails. #76's
  per-account OTP limits also apply.
- Ineligible accounts (already pending, suspended, deleted) get the same 400
  as a wrong code.
- Logs mask the email (`t***@example.com`) and never contain the code.
- CORS for these paths only: `ACCOUNT_DELETION_ALLOWED_ORIGINS`, no
  credentials, `Retry-After` exposed.
- Per-IP limits trust `X-Forwarded-For` only from
  `ACCOUNT_DELETION_TRUSTED_PROXIES` (IPs or CIDRs, comma separated).

## 4. Request account deletion

Use the same signed-in account for all three POST requests under
`/api/v1/account`. Send JSON over HTTPS with the application bearer token.

1. Send `{"email":"user@example.com"}` to `/send-deletion-otp` using the registered address.
   The code lasts up to five minutes from generation. The response reports
   `data.expires_in` in whole seconds remaining at activation and
   `data.resend_after` in seconds until the one-minute resend interval ends.
   The hourly limit is five sends. Respect HTTP 429 and `Retry-After`.
2. Send `{"otp":"012345"}` to `/verify-deletion-otp`. Preserve all six ASCII digits
   as a string. Five incorrect attempts invalidate the challenge.
   Use the returned `data.deletion_authorization_token` within five minutes.
   A new challenge replaces the old code and any outstanding authorization.
3. Pass that authorization to `/delete-request`. An active call blocks deletion
   before consumption. A database failure after consumption requires fresh verification.

Invalid or expired verification credentials return HTTP 400. Malformed requests
return 422. Unavailable verification storage or disabled OTP delivery returns 503
for the affected operation. Never log or persist verification or recovery credentials.
Sensitive responses use `Cache-Control: no-store`.

    POST /api/v1/account/delete-request

Headers:

    Authorization: Bearer <application-access-token>
    Content-Type: application/json
    Accept-Language: en

Example request:

```json
{
  "reason": "insufficient_coins",
  "deletion_authorization_token": "<single-use value from verify-deletion-otp>",
  "feedback": "I do not have enough coins."
}
```

Supported deletion reasons:

| Value | Description |
| --- | --- |
| insufficient_coins | Insufficient coins |
| privacy_concern | Privacy concerns |
| not_interested | No longer interested |
| high_cost | High cost |
| bad_experience | Bad experience |
| safety_concern | Safety concerns |
| taking_a_break | Taking a break |
| other | Other reasons |

Validation:

- reason is required.
- feedback is optional.
- Feedback is trimmed and must contain between 1 and 2000
  characters when supplied as a string.
- Unexpected request fields are rejected.

Example successful response:

```json
{
  "success": true,
  "message": "Account deletion requested successfully.",
  "data": {
    "status": "pending_deletion",
    "is_deletion_requested": true,
    "deletion_requested_at": "2026-12-15T10:00:00Z",
    "scheduled_deletion_at": "2027-01-14T10:00:00Z",
    "deletion_reason": "insufficient_coins",
    "deleted_at": null,
    "days_remaining": 30,
    "can_recover": true
  }
}
```

The frontend should display the recovery deadline and clear its
existing application authentication credentials after successful
deletion request.

The backend revokes existing refresh tokens and restricts normal
access to the pending-deletion account.

Do not assume an existing application access token remains usable
for subsequent status requests.

### Active-call restrictions

Account deletion is blocked for callers and hosts participating in an active call.

| Call status | Account deletion |
| --- | --- |
| initiated | Blocked |
| ringing | Blocked |
| accepted | Blocked |
| ended | Allowed subject to eligibility |
| rejected | Allowed subject to eligibility |
| cancelled | Allowed subject to eligibility |
| failed | Allowed subject to eligibility |

Unrelated active calls do not prevent account deletion.

The delete-request endpoint returns HTTP 409 Conflict.

Localization key: account_deletion.active_call

Example English response:

    {"detail": "Please end or cancel your ongoing call before requesting account deletion."}

The frontend should allow the user to end, reject or cancel the call before retrying.

An active-call rejection does not change deletion metadata, revoke tokens, queue notifications or modify wallet balances.

## 5. Retrieve account deletion status

    GET /api/v1/account/deletion-status

Headers:

    Authorization: Bearer <application-access-token>
    Accept-Language: en

Example response for an account without a pending deletion request:

```json
{
  "success": true,
  "message": "Account deletion status retrieved successfully.",
  "data": {
    "status": "active",
    "is_deletion_requested": false,
    "deletion_requested_at": null,
    "scheduled_deletion_at": null,
    "deletion_reason": null,
    "deleted_at": null,
    "days_remaining": null,
    "can_recover": false
  }
}
```

This endpoint uses the standard authenticated-user dependency.

For users whose normal application access has been invalidated,
use the Google identity recovery-status endpoint instead.

## 6. Check account recovery status

    POST /api/v1/account/recovery-status

Headers:

    Content-Type: application/json
    Accept-Language: en

Example request:

```json
{
  "id_token": "<google-id-token>"
}
```

The Google ID token must be obtained through the supported Google
authentication flow.

The backend verifies Google identity and locates an existing
account using its Google ID.

This endpoint:

- Does not create a new account.
- Does not identify an account using email alone.
- Does not issue normal application access or refresh tokens.
- Rejects invalid or stale recovery credentials.
- Returns a dedicated recovery token for eligible accounts.
- Sets Cache-Control: no-store on successful responses.

Example eligible recovery response:

```json
{
  "success": true,
  "message": "Account recovery status retrieved successfully.",
  "data": {
    "status": "pending_deletion",
    "is_deletion_requested": true,
    "deletion_requested_at": "2026-12-15T10:00:00Z",
    "scheduled_deletion_at": "2027-01-14T10:00:00Z",
    "deletion_reason": "privacy_concern",
    "deleted_at": null,
    "days_remaining": 30,
    "can_recover": true,
    "recovery_token": "<recovery-token>",
    "recovery_token_expires_in": 300
  }
}
```

The recovery token lifetime is at most 300 seconds and recovery
must also occur before the account recovery deadline.

The frontend must use the returned status, can_recover value and
token expiry information rather than calculating eligibility itself.

Do not log, persist unnecessarily, or include recovery credentials
in URLs.

## 7. Recover account

    POST /api/v1/account/cancel-deletion

Headers:

    Content-Type: application/json
    Accept-Language: en

Example request:

```json
{
  "recovery_token": "<recovery-token>"
}
```

Example successful response:

```json
{
  "success": true,
  "message": "Account recovered successfully.",
  "data": {
    "is_deletion_requested": false,
    "recovered_at": "2026-12-16T10:00:00Z",
    "requires_login": true
  }
}
```

After successful recovery:

1. Discard the recovery token.
2. Clear any previously stored application credentials.
3. Redirect the user to the normal login flow.
4. Obtain fresh application authentication tokens.
5. Reload account and profile information.

Recovery does not automatically create an authenticated session.

## 8. HTTP errors

The following response codes are documented by the account
deletion API.

| HTTP code | Meaning |
| --- | --- |
| 200 | Successful operation |
| 401 | Invalid authentication or recovery credentials |
| 403 | Account access or operation not allowed |
| 404 | Account not found |
| 409 | Active call prevents deletion or no pending deletion request |
| 410 | Recovery expired or account already deleted |
| 422 | Request validation failure |
| 500 | Internal service error |
| 503 | Database or service unavailable |

Not every response code applies to every endpoint.

HTTP 409 for delete-request indicates an active call.
HTTP 409 for cancel-deletion indicates no pending deletion request.
Active-call errors are localized using account_deletion.active_call.
The localization key is internal and is not a separate response field.


The frontend must handle errors according to the endpoint's
OpenAPI contract and actual response.

Deletion and recovery mutations commit on success and roll back
on handled service or database failures.

Database failures return a safe localized service-unavailable
response rather than exposing database error details.

## 9. Localization

Supported application languages:

| Code | Language |
| --- | --- |
| en | English |
| hi | Hindi |
| kn | Kannada |
| ml | Malayalam |
| ta | Tamil |
| te | Telugu |

Example header:

    Accept-Language: ml

API response messages are localized. Machine-readable status
values, field names and deletion reason values remain stable.

Account deletion emails use the user's preferred language.

## 10. Authentication and service integration

The account deletion lifecycle integrates with:

- Application authentication dependencies.
- Access and refresh token invalidation.
- Google authentication and recovery.
- Account status checks.
- Host availability and presence.
- Call eligibility and call-related restrictions.
- Host rating operations.
- Referral operations.
- WebSocket authentication and ticket validation.

Recovery credentials are separate from normal application
authentication credentials.

Previously invalidated application credentials must not be
treated as valid after recovery.

### Personalized offers and languages

Pending and deleted accounts are excluded from scheduled offer selection.
Manual generation returns `account_unavailable` when offers are enabled,
and administrator previews return 404. Normal authentication restrictions
also block access to existing offers and new purchases. Recovery restores
eligibility subject to the usual expiry, campaign and usage limits. It
preserves both the spoken language list and the separate preferred language.

### Call creation and deletion concurrency

Account deletion locks the requesting user before checking active calls.

Call creation locks both participant user records in consistent UUID order and rechecks account eligibility.

| First successful transaction | Competing operation | Result |
| --- | --- | --- |
| Call creation | Caller deletion request | HTTP 409 |
| Call creation | Host deletion request | HTTP 409 |
| Caller deletion request | Call creation | HTTP 403 |
| Host deletion request | Incoming call creation | HTTP 409 |

Four PostgreSQL concurrency tests verified these transaction orderings using actual lock contention.

Wallet charging formulas, coin rates, ledger immutability and wallet triggers remain unchanged.

These tests are not an exhaustive deadlock analysis or complete LiveKit lifecycle test.

## 11. Database fields and migrations

The account deletion migration adds these fields to users:

| Field | Purpose |
| --- | --- |
| is_deletion_requested | Pending deletion flag |
| deletion_requested_at | Request timestamp |
| scheduled_deletion_at | Recovery deadline |
| deletion_reason | Selected deletion reason |
| deletion_feedback | Optional feedback |
| deleted_at | Soft deletion completion timestamp |
| tokens_invalidated_at | Authentication invalidation timestamp |

Existing users receive safe default values:

- is_deletion_requested is false.
- New optional timestamps and metadata are null.

The migration also introduces deletion-state constraints and
an index for pending deletion deadlines.

The email delivery migration adds delivery_failures to
outbox_events with a default of zero and a nonnegative constraint.

Migration sequence verified for this feature:

    5f9dace3447a
      |-- 43c4246db0d1 -> ca348f4f9cdf ------------------------+
      |-- 20261212_0001 -> 20261212_0002 -> 20261216_0001 ----+
                                    |                         |
                                    |                   7d4a0c83e1bf
                                    +-> 20261216_0002 ------+  |
                                                            20261218_0001 (head)

| Revision | Purpose |
| --- | --- |
| 5f9dace3447a | Baseline used for migration verification |
| 43c4246db0d1 | Account deletion and recovery fields |
| ca348f4f9cdf | Outbox delivery failure counter |
| 20261212_0001 | Spoken languages, separate from the email language preference |
| 20261212_0002 | Language catalog and seed data |
| 20261216_0001 | Personalized offers and purchase snapshots |
| 7d4a0c83e1bf | Join the two migration branches without further schema changes |
| 20261216_0002 | Superseded web deletion migration from #78; now a no-op kept because main ran it |
| 20261218_0001 | Single head joining 7d4a0c83e1bf and 20261216_0002; no schema changes |

43c4246db0d1 adds each column, constraint and index only if it is missing,
so it also runs on databases where the original 20261216_0002 already added
users.deleted_at. Before adding ck_users_deleted_account_inactive it marks
rows with deleted_at set as inactive. Objects left by the original
20261216_0002 (account_deletion_otps, account_deletion_events,
account_deletion_rate_hits, users.deletion_source, users.purge_after,
users.legal_hold) are unused and left in place.

Before deployment:

    python -m alembic heads
    python -m alembic current

Confirm that the migration graph has the expected head and that
the target database is correct.

Apply migrations through the approved deployment process:

    python -m alembic upgrade head

At the time of feature verification, the expected head was
20261218_0001. Recheck the migration graph after integrating other
branches.

Never run migration tests against a production database.

## 12. Data preservation

Account deletion is implemented as soft deletion.

Existing records, including wallet balances and immutable
wallet transaction history, must not be physically removed by
the account deletion feature.

Migration verification used isolated PostgreSQL databases
and synthetic records.

The following records were preserved during migration upgrade,
downgrade and re-upgrade:

- Two existing users.
- Two existing wallets.
- Two wallet ledger transactions.
- Three existing outbox events.

The combined wallet and ledger totals remained 1600 coins.

Wallet integrity triggers were not disabled during verification.

Soft deletion is not equivalent to personal-data erasure.
Any additional retention, anonymization or legal erasure
requirements require a separately approved policy.

## 13. Account deletion worker

Start the worker using:

    python -m app.workers.account_deletion_worker

Current implementation:

| Setting | Value |
| --- | --- |
| Scan interval | 60 seconds after each cycle |
| Batch size | 50 accounts |

The worker processes expired deletion requests in database
transactions and continues processing batches until the current
cycle has fewer than 50 finalized accounts.

Failed transactions are rolled back.

The worker logs processing failures and continues on subsequent
cycles.

Finalization is asynchronous. An account may remain in
recovery_expired status until the worker processes it.

Run the worker as a supervised process and monitor its health.

## 14. Email notification configuration

Keep email delivery disabled pending explicit approval. The OTP endpoint
requires Resend and the account deletion email flag. With the settings below,
OTP delivery is unavailable and a new deletion cannot be initiated through the normal flow.

Provision a dedicated random 32-byte signing secret through the runtime secret
manager as `ACCOUNT_DELETION_OTP_SECRET` (64 lowercase hexadecimal characters).
Use the same value across API replicas. Rotation invalidates outstanding OTP
challenges. Configure `REDIS_URL` for the isolated environment. Remote OTP
storage requires `rediss://` with certificate and hostname verification.
Before a separately authorized Resend rollout, provision `RESEND_API_KEY` and
confirm the verified sender in `RESEND_FROM_EMAIL`. Keep both providers disabled
during local testing.

Required safe deployment values:

```dotenv
EMAIL_PROVIDER=smtp
SMTP_ENABLED=false
RESEND_ENABLED=false
ACCOUNT_DELETION_EMAIL_ENABLED=false
ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED=false
```

Configuration defaults:

| Variable | Default |
| --- | --- |
| ACCOUNT_DELETION_EMAIL_ENABLED | false |
| ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED | false |
| ACCOUNT_DELETION_EMAIL_MAX_FAILURES | 10 |
| ACCOUNT_DELETION_EMAIL_REMINDER_DAYS | 7 |
| ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS | 24 |
| EMAIL_PROVIDER | smtp (set resend for OTP email) |
| RESEND_ENABLED | false |
| RESEND_API_KEY | Empty (secret, set in Coolify) |
| RESEND_FROM_EMAIL | no-reply@emotalker.com |
| RESEND_FROM_NAME | EmoTalker |
| ACCOUNT_DELETION_OTP_SECRET | Empty (64 hex characters, secret) |
| ACCOUNT_DELETION_ALLOWED_ORIGINS | https://emotalker.com,https://www.emotalker.com |
| ACCOUNT_DELETION_TRUSTED_PROXIES | Empty |
| SMTP_ENABLED | false |
| SMTP_HOST | Empty |
| SMTP_PORT | 587 |
| SMTP_USERNAME | Empty |
| SMTP_PASSWORD | Empty |
| SMTP_FROM_EMAIL | Empty |
| SMTP_FROM_NAME | Emotalker |
| SMTP_USE_TLS | true |
| SMTP_USE_SSL | false |
| SMTP_TIMEOUT_SECONDS | 10 |

The SMTP password is represented as a secret configuration value.

Production credentials must be provided through the approved
deployment secret-management mechanism.

Never commit SMTP credentials, database passwords, Google
credentials, JWT secrets or environment files to Git.

The SMTP host, sender identity, authentication requirements,
port and transport security must be confirmed with the provider
before activation.

## 15. Notification schedule

The four emails include HTML and plain text in the account's preferred
language (English, Malayalam, Hindi, Kannada, Tamil or Telugu), with English
as the fallback. Recovery deadlines use UTC and preserve microseconds.

| Notification | Trigger |
| --- | --- |
| Verification code | Direct delivery before a deletion request |
| Deletion request confirmation | Day 0, after a successful deletion request |
| Deletion completion confirmation | After successful soft deletion at or after the Day 30 deadline |
| Recovery confirmation | After successful account recovery before the deadline |

Day 23 and Day 29 reminder emails are not part of the
selected notification policy.

Keep the reminder feature disabled:

    ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED=false

The reminder configuration and implementation are retained
for possible future use but must not be enabled without
an explicitly approved policy change.

Day 30 represents the recovery deadline. The completion
email is queued only after successful finalization.
Actual delivery time depends on worker processing and
provider availability.

When account deletion email notifications are disabled,
email events are not queued.

When reminders are disabled, new reminder events are not
queued and reminder delivery is deferred.

Enabling notifications later does not automatically
backfill notifications for earlier lifecycle transitions.

SMTP and account deletion email notifications remain
disabled until configuration, controlled delivery testing,
and activation approval are completed.

## 16. Email notification worker

Start the worker using:

    python -m app.workers.account_deletion_email_worker

Current implementation:

| Setting | Value |
| --- | --- |
| Idle polling interval | 5 seconds |
| Processing lease | 300 seconds |
| Maximum retry delay | 300 seconds |
| Deferred retry delay | 300 seconds |
| Maximum delivery failures | 10 by default |

Account deletion email events use the outbox event prefix:

    account_deletion.email.

Events are queued within the associated account lifecycle
database transaction.

The worker uses database row locking with SKIP LOCKED and
processing leases to coordinate concurrent consumers.

The worker verifies lease ownership before delivery and before
recording the delivery outcome.

The event payload contains the user identifier and lifecycle
timestamps. The recipient email address and preferred language
are obtained from the current user record at delivery time.

Before delivery, the worker validates the event and checks
current account eligibility.

The worker requires both the selected provider and account deletion notifications.
Rate limits, quota limits and shared cooldowns defer delivery without consuming
the delivery failure budget. Transient delivery failures count toward the retry
limit. Permanent provider rejections end processing for that event.

The general outbox worker and the account deletion email
worker must both remain correctly configured.

## 17. Notification delivery outcomes

| Outcome | Behaviour |
| --- | --- |
| sent | Event closed with no last_error |
| suppressed | Ineligible event closed |
| rejected | Invalid event closed |
| deferred | Event rescheduled |
| Delivery failure | Failure counter incremented and retry scheduled |
| Retry limit exceeded | Event closed with failure information |

The attempts field counts processing claims.

The delivery_failures field counts handled email delivery
failures and is separate from processing attempts.

Retry delay uses bounded exponential backoff.

The published_at field indicates that an event has been closed.
It does not necessarily indicate successful email delivery.

Inspect last_error to distinguish successful delivery from
suppression, rejection and retry exhaustion.

SMTP delivery and database acknowledgement are separate
operations. Exactly-once email delivery is not guaranteed.

A process failure after SMTP acceptance but before database
acknowledgement can result in a repeated delivery attempt.

Eligibility is checked before delivery, but an account state
change during the external SMTP operation cannot retract an
email already accepted by the provider.

## 18. Local application startup

Use the existing project virtual environment and approved
local PostgreSQL and Redis configuration.

Install dependencies when required:

    python -m pip install -r requirements.txt

Verify and apply migrations against the intended local database:

    python -m alembic heads
    python -m alembic upgrade head

Start the API:

    python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

Run required workers in separate supervised processes or
separate local terminals.

Existing calling workers:

    python -m app.workers.call_billing_worker
    python -m app.workers.call_timeout_worker
    python -m app.workers.outbox_worker

Account deletion workers:

    python -m app.workers.account_deletion_worker
    python -m app.workers.account_deletion_email_worker

Keep all four email feature flags disabled during local
verification unless conducting a separately approved SMTP test.

## 19. Docker deployment

The Dockerfile uses Python 3.11 slim.

The container applies Alembic migrations before starting:

1. Call billing worker.
2. General outbox worker.
3. Call timeout worker.
4. Personalized offer worker.
5. Account deletion worker.
6. Account deletion email worker.
7. FastAPI application through Uvicorn on port 8000.

Example image build:

    docker build -t emotalker-backend:account-deletion .

Supply the approved runtime environment and network configuration
when deploying the image.

PostgreSQL, Redis and other existing application dependencies
must be reachable from inside the container.

Do not assume that localhost inside the container refers to
services running on the Docker host.

The container supervises its child processes and exits when
one of them exits, cleaning up the remaining processes.

Configure deployment-level restart supervision and monitoring.

Coordinate database migration execution when deploying multiple
replicas. Do not allow uncontrolled concurrent migration runs.

The .dockerignore excludes environment files, private keys,
Git metadata, virtual environments and generated files.

The repository did not contain a tracked Docker Compose file
or environment example during feature verification.

No new Compose configuration is required by this feature
documentation.

## 20. Swagger documentation

Complete REST API reference:

    http://127.0.0.1:8000/docs

Dedicated account deletion reference:

    http://127.0.0.1:8000/docs/account-deletion

The Account Deletion section contains six endpoints, including OTP submission
and verification. The example authorization is synthetic and cannot authorize
a deletion request.

Use the generated OpenAPI schemas for current request and
response definitions.

## 21. Testing and verification

Representative feature tests:

    python -m pytest tests/test_account_deletion_api.py -q
    python -m pytest tests/test_account_deletion_service.py -q
    python -m pytest tests/test_account_deletion_auth.py -q
    python -m pytest tests/test_recovery_security.py -q
    python -m pytest tests/test_account_deletion_worker.py -q
    python -m pytest tests/test_account_deletion_concurrency.py -q

Call creation and account deletion concurrency tests:

    python -m pytest tests/test_account_deletion_call_concurrency.py -v

These tests require an explicitly configured
ACCOUNT_DELETION_CONCURRENCY_DATABASE_URL matching
DATABASE_URL and pointing to the dedicated local database
talkbee_account_deletion_concurrency_test.

The tests verify actual PostgreSQL lock contention,
both transaction orderings, caller and host restrictions,
and unchanged wallet balances.

Synthetic records are retained in this disposable database
to preserve immutable wallet ledger entries.

SMTP and all account deletion email flags must remain
disabled during these tests.


Email and notification tests:

    python -m pytest tests/test_email_service.py -q
    python -m pytest tests/test_account_deletion_email_service.py -q
    python -m pytest tests/test_account_deletion_notification_service.py -q
    python -m pytest tests/test_account_deletion_notification_eligibility.py -q
    python -m pytest tests/test_account_deletion_notification_delivery.py -q
    python -m pytest tests/test_account_deletion_email_worker.py -q
    python -m pytest tests/test_account_deletion_email_worker_concurrency.py -q

PostgreSQL and Redis integration tests require approved,
isolated test infrastructure.

Verification completed during feature development:

- Account deletion and recovery API tests.
- Authentication and recovery security tests.
- Concurrent account lifecycle operation tests.
- Background worker tests.
- Email scheduling, eligibility and delivery tests.
- PostgreSQL integration tests.
- Redis and WebSocket integration verification.
- Docker build and runtime verification.
- Migration upgrade with existing synthetic records.
- Migration downgrade and re-upgrade.
- Wallet and ledger preservation verification.
- Localization and Swagger verification.

Historical regression results from earlier development runs:

- Active-call protection regression run: 227 tests passed
  in 18.15 seconds.
- Dedicated PostgreSQL call concurrency run: 4 tests passed
  in 4.73 seconds.
- Backend regression run before active-call protection:
  3646 tests passed.
- Combined verification: 3800 passed out of 3801 tests.
- One pre-existing profile OpenAPI documentation test failure
  was also reproduced on develop.

The test totals describe separate recorded verification runs
and must not be added together.

Real SMTP delivery has not yet been verified.

## 22. Rollback precautions

Migration downgrade and re-upgrade were verified using an
isolated PostgreSQL database with synthetic existing records.

The downgrade removes the new account deletion fields and
the outbox delivery failure counter.

The verification used default values for the newly introduced
fields. It does not establish that populated account deletion
metadata or delivery failure counters survive a downgrade.

Production downgrade can therefore lose:

- Pending deletion state.
- Recovery deadlines.
- Deletion reasons and feedback.
- Soft deletion timestamps.
- Token invalidation timestamps.
- Email delivery failure counters.

Do not perform an automatic production schema downgrade.

An approved rollback plan must include:

- Database backup and recovery verification.
- Review of existing pending and deleted accounts.
- Preservation of authentication restrictions.
- Review of outstanding email events.
- Application and database schema compatibility.
- Coordination of API and background worker processes.

Prefer an approved compatible rollback or forward fix where
appropriate.

## 23. Operational monitoring

Monitor:

- Account deletion worker availability.
- Expired requests awaiting finalization.
- Account lifecycle processing failures.
- Email worker availability.
- Pending and deferred email outbox events.
- Email delivery failure counts.
- Retry-exhausted events.
- SMTP configuration errors.
- Database and Redis connectivity.
- Container restarts and unexpected child-process exits.

Do not include recovery tokens, SMTP credentials, private
feedback or unnecessary personal data in operational logs.

## 24. Pending approvals

The following items remain pending:

- SMTP provider configuration from Dev1.
- Approval of final email templates, branding, and application links.
- Controlled real SMTP delivery testing.
- Approval to activate email notifications.
- Final production deployment authorization.

Recovery and scheduled soft deletion can proceed while email is disabled.
New requests require successful email verification.

## 25. Deployment checklist

Before deployment:

- [ ] Final code and security review completed.
- [ ] Feature branch reviewed and approved.
- [ ] Migration graph verified after branch integration.
- [ ] Target database and backup verified.
- [ ] PostgreSQL and Redis connectivity confirmed.
- [ ] Runtime environment and secrets configured.
- [ ] All four email feature flags remain disabled.
- [ ] Required workers configured and supervised.
- [ ] Docker image verified.
- [ ] Regression test results reviewed.
- [ ] Known pre-existing OpenAPI failure acknowledged.
- [ ] Rollback procedure approved.

After deployment:

- [ ] Expected database migration head confirmed.
- [ ] API health verified.
- [ ] Dedicated Swagger section accessible.
- [ ] Required workers running.
- [ ] Approved account lifecycle smoke tests completed.
- [ ] Authentication restrictions verified.
- [ ] Wallet and ledger integrity monitored.
- [ ] Email flags verified as disabled.
- [ ] Worker and application logs reviewed.

Email activation is a separate approved operational change.
