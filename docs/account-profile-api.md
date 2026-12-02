# Authenticated dashboard profile

Call `GET /api/v1/auth/me` after login and after restoring a session. Supply
`Authorization: Bearer <TalkBee access token>`. No user ID or request body is
required or used. Optional `Accept-Language` localizes the success/error message.

```json
{
  "success": true,
  "message": "User profile retrieved successfully",
  "data": {
    "id": "33333333-3333-4333-8333-333333333333",
    "google_id": "google-subject",
    "email": "user@example.com",
    "name": "Jordan",
    "profile_picture": null,
    "is_active": true,
    "created_at": "2026-12-01T10:30:00Z",
    "preferred_language": "en",
    "wallet": {
      "id": "44444444-4444-4444-8444-444444444444",
      "coin_balance": 1000,
      "is_active": true
    },
    "host": {
      "id": "55555555-5555-4555-8555-555555555555",
      "display_name": "Jordan Host",
      "profile_picture": null,
      "audio_enabled": true,
      "video_enabled": true,
      "is_active": true,
      "average_rating": 4.5,
      "total_ratings": 2
    }
  }
}
```

Missing wallets and host profiles return `null`; this read endpoint does not
create either. The existing wallet schema has no independent active/inactive
status, so an existing wallet returns `is_active: true`. `coin_balance` maps to
the persisted integer `wallets.balance_coins`; no currency conversion occurs.
An inactive host is still included with its real `is_active` value. Host
activation is distinct from online presence and readiness to receive calls.
Use the existing presence APIs for live availability.

Host average and total come from SQL aggregates over that host's submitted
ratings, rounded to two decimals; both are zero when unrated. The endpoint uses
three bounded SELECTs: authenticated user, its wallet, and its host (including
rating aggregates). It does not load review lists or related user collections.

Missing, malformed, expired and refresh tokens return 401 with
`WWW-Authenticate: Bearer`; a missing token subject account also returns 401.
Inactive users return 403. The shared `get_current_user` dependency now returns
403 for inactive accounts across protected REST endpoints; refresh-token
rotation keeps its existing 401 behavior.

Explicit response schemas exclude password hashes, refresh tokens, OAuth tokens,
JWTs and internal referral fields. Wallets and hosts are filtered by the verified
token subject. Client-supplied IDs cannot select another account.

This extends the former flat `/auth/me` response to the dashboard envelope;
clients must now read profile fields from `response.data`. `preferred_language`
is retained there. `/api/v1/profile` remains the existing basic profile API.
No database migration is needed.

Run the profile tests and authentication/documentation regressions:

```powershell
python -m pytest -p no:cacheprovider tests/test_account_api.py tests/test_auth_dependencies_localization.py tests/test_openapi_documentation.py -q
```

Profile tests run against an isolated in-memory database and additionally against
PostgreSQL when `CALLS_TEST_DATABASE_URL` is configured. They use signed JWTs,
actual SQL aggregation, wallet ledger funding, and a query-count assertion.

To verify the profile and related authentication, rating, wallet, referral, host,
and call regression suites against a freshly migrated PostgreSQL database:

```powershell
python scripts/verify_profile_postgres.py
```

The runner reads connection credentials from `DATABASE_URL` or `.env`. The
database account needs `CREATEDB` permission. It creates a uniquely named
`talkbee_profile_<uuid>_test` database, applies all Alembic migrations, configures
the child test process, and drops only that generated database on completion,
including when tests fail. It never migrates or modifies the application
database and does not save test credentials to disk.
