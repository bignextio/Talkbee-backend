# Referral management and reward contract

> The program now has admin-editable settings, qualification modes, fraud review,
> share links via `/go/ref/<code>` and the `/api/v1/referrals` app API. See
> `docs/REFERRAL_PROGRAM.md`. The `/referrals/*` endpoints below still work unchanged;
> the env amounts in the table below now only seed `referral_settings`.

All five referral endpoints require `Authorization: Bearer <access_token>` for an
active account. Paths below are the exact Jira paths, without an `/api/v1` prefix.
Request and response examples are also available in `/docs`.

## Starting policy

These defaults were chosen because the Jira does not specify reward amounts or
qualification rules. They are server configuration, never client inputs:

| Setting | Default | Meaning |
| --- | --- | --- |
| `REFERRAL_CLAIM_WINDOW_HOURS` | 24 | Claim window after creation of a new Google account |
| `REFERRAL_MIN_CALL_SECONDS` | 60 | Minimum connected time in a completed paid call |
| `REFERRAL_REFERRER_COINS` | 100 | Coins credited to the referrer |
| `REFERRAL_REFERRED_COINS` | 50 | Coins credited to the new user |
| `REFERRAL_LINK_BASE_URL` | `https://talkbee.app/referral` | Configurable referral landing/deep-link base |

The link base is a starting contract, not a website provisioned by this backend.
Confirm the real Flutter/App Link/Universal Link destination before release.
Existing accounts receive codes but **no** new-user claim window. Attribution
must happen before the first completed paid call. Only the first qualifying call
after attribution produces rewards. There is no reward just for registration,
validation, claiming, package selection, or a short/unpaid/failed call.

## API contract

| Method | Path | Result |
| --- | --- | --- |
| GET | `/referrals/me` | Stable `referral_code`, `referral_link`, `is_active` |
| GET | `/referrals/me/stats` | `total_referrals`, `successful_referrals`, `coins_earned` |
| GET | `/referrals/history?page=1&limit=20` | Scoped history and `total`, `page`, `limit` |
| POST | `/referrals/validate` | `{"success":true,"data":{"valid":true}}` |
| POST | `/referrals/claim` | HTTP 201 and the registered referral record |

The two POST bodies are `{"referral_code":"A1B2C3D4E5"}`. Codes are ten uppercase
alphanumeric characters; input is trimmed and normalized to uppercase. Extra
fields (including user IDs, coins and reward status) are rejected with HTTP 422.

Example code response:

```json
{
  "success": true,
  "data": {
    "referral_code": "A1B2C3D4E5",
    "referral_link": "https://talkbee.app/referral?referral_code=A1B2C3D4E5",
    "is_active": true
  }
}
```

Validation returns `valid: false` for missing/disabled codes, inactive owners and
self-referrals; it creates no records. Malformed codes return 422. Claiming an
invalid or disabled code returns 404, self-referrals return 422, repeat claims
return 409, and old/expired accounts or retroactive claims return 403. Invalid,
expired, refresh-only, inactive-account and unknown-account JWTs return 401.

History is newest first, with a limit from 1 to 100. It includes only records in
which the current user is a participant, their role, credited bonus coins and the
linked wallet transaction ID. It does not return email addresses or names.
Statistics count outbound referrals and qualified/rewarded successes; earned
coins include all credited referral bonuses for the current user in either role.

## Flutter registration and attribution

1. Capture `referral_code` from the incoming referral link and retain it through
   Google sign-in.
2. Prefer sending it in the existing registration request:
   `POST /api/v1/auth/google` with
   `{"id_token":"<google_id_token>","referral_code":"A1B2C3D4E5"}`.
3. The backend verifies Google, creates the account, attributes the referral,
   creates its wallet and issues tokens in one transaction. An invalid code rolls
   back signup. Existing-account logins with a referral code are rejected with
   403; retry ordinary login without a code. Never reclassify them as new users.
4. If the referral was not supplied at signup, call `/referrals/claim` with the
   new account's JWT within the server-issued claim window, before paid activity.
5. Use history/stats and the existing wallet endpoints to display eventual bonus
   status. The client cannot mark a referral qualified or request coin credits.

Confirm the link destination, endpoint prefix, error handling, and attribution
handoff with the Flutter intern before release. This document is the proposed
contract; no external coordination or messages have been sent.

## Trusted qualification and wallet consistency

The existing call billing worker invokes referral qualification after an ended
call is fully reconciled. The backend checks connected/ended timestamps, positive
coins charged, a persisted debit ledger entry, active participants, and registered
attribution preceding connection. Failed and unconnected calls do not qualify.
Run the existing `app.workers.call_billing_worker` process in deployment; referral
rewards do not require a separate public API or a new wallet system.

The referral row is locked and both wallets are locked in UUID order. Both
credits, their `referral_rewards` rows, the `rewarded` status and billing
reconciliation commit atomically. Any error rolls them back for retry. A savepoint
also protects the reward pair if a service caller catches an exception.

Unique `(referral_id, reward_type)` rewards, unique wallet transaction links and
ledger keys `referral:<referral_uuid>:referrer|referred` prevent duplicate credits.
Each reward links to an ordinary `credit` in the existing wallet ledger, with
description `TalkBee referral bonus (referrer|referred)`. The reward table, ledger
link, description and key distinguish bonuses from purchases and host earnings.
These bonuses increase the ordinary spendable coin balance; they are not a new
wallet or a second balance. Credited amounts remain in the ledger if settings
change later.

PostgreSQL generates one unique code for each existing user during migration and
for future user insertions via a trigger. Unique/FK/check constraints enforce code
format, one code per user, one referrer per new account, no self-referral, valid
states, positive rewards and mandatory ledger links for credited rewards. A
trigger also checks that the attributed code belongs to the stated referrer.

## Migration and tests

The migration is `20261201_0001`, following coin packages `20261127_0003`.
Upgrade only after the previous migration history is correct:

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
```

Use a fresh disposable PostgreSQL database with a name ending in `_test`. Set
both `DATABASE_URL` and `CALLS_TEST_DATABASE_URL` to its SQLAlchemy psycopg URL,
migrate it, then run:

```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider tests/test_referrals.py tests/test_referrals_postgres.py tests/test_google_auth.py tests/test_google_auth_localization.py tests/test_wallet_api.py tests/test_wallet_localization.py tests/test_coin_packages.py tests/test_billing_service.py tests/test_call_termination.py tests/test_openapi_documentation.py -q
```

Most integration tests roll back their transactions. The concurrent test commits
records to exercise independent database connections; dispose of the entire test
database afterwards. Never run these tests against the application database.
