# Post-call host ratings

## Submit a rating

`POST /api/v1/calls/{call_id}/rating` requires a Bearer **access** JWT for an active
account. The caller supplies only:

```json
{
  "rating": 5,
  "review": "Excellent audio quality and a great experience."
}
```

`rating` must be an integer from 1 through 5; booleans, fractional numbers and
numeric strings are rejected. `review` is optional, trimmed, and stored as null
when omitted, null, empty or whitespace-only. Unknown fields are rejected, so
clients cannot select a reviewer/host or set averages and counts.

The authenticated account must equal the call's persisted `caller_id`. The host
is taken from that call's `host_id`. Either audio or video is supported.

The existing call lifecycle uses **`ended`** for a completed call. Eligibility
requires this status, a trusted non-null `connected_at`, and an `ended_at` after
connection and no later than server time. An accepted call that was ended before
ever connecting is ineligible. Initiated, ringing, missed (`failed` with
`failure_reason=no_answer`), failed, rejected and cancelled calls are ineligible.
There is no minimum paid duration or billing-reconciliation requirement for a
rating. Those conditions belong to referral rewards, not this feature.

HTTP 201 returns `success: true` and `data` with the saved rating's `id`, `call_id`,
`host_id`, `rating`, `review`, `created_at` and `updated_at`. Reviewer account
information is not returned. There is no rating-edit or delete API in this task.

| Status | Meaning |
| --- | --- |
| 401 | Missing, invalid, expired or non-access JWT; unknown user |
| 403 | Inactive account, or authenticated account did not initiate the call, including the host |
| 404 | Call does not exist |
| 409 | Call is ineligible or has already been rated |
| 422 | Invalid UUID, rating, review type or unexpected fields |
| 503 | Rating persistence failed; internal database details are hidden |

Submission locks the call row and inserts one rating in the same transaction.
Concurrent submissions are serialized; one returns 201 and the other 409. The
database's unique `call_id` constraint also prevents duplicate ratings from other
writers. Failure rolls back the insert. No wallet, ledger, earnings, referral or
call-state change is made by rating submission.

## Public host summary

`GET /api/v1/hosts/{host_id}/ratings?page=1&limit=20` is public, consistent with the
existing public host profile. Submission always requires authentication.

```json
{
  "success": true,
  "data": {
    "host_id": "33333333-3333-4333-8333-333333333333",
    "average_rating": 4.5,
    "total_ratings": 2,
    "rating_distribution": {"1": 0, "2": 0, "3": 0, "4": 1, "5": 1},
    "reviews": [
      {"rating": 5, "review": "Excellent experience.", "created_at": "2026-12-01T10:30:00Z"},
      {"rating": 4, "review": null, "created_at": "2026-12-01T10:00:00Z"}
    ],
    "page": 1,
    "limit": 20,
    "total_pages": 1
  }
}
```

- Average, total and distribution cover **all** ratings for this host, regardless
  of the requested page. Average is rounded to two decimal places.
- All five distribution buckets are present, including zero counts.
- The `reviews` page includes ratings without written feedback as `review: null`.
- Ordering is newest `created_at` first, then rating UUID descending for stable
  ties. Page is at least 1; limit is between 1 and 100.
- A host with no ratings returns average 0, count 0, all-zero distribution, an
  empty review list and zero total pages. Beyond-last pages return an empty list
  while retaining the host-wide aggregates.
- Missing hosts return 404; invalid UUIDs or pagination return 422.
- Public reviews contain only `rating`, `review` and `created_at`. No reviewer
  names, account IDs, call IDs, emails, tokens or profile details are added by the
  backend. Written feedback itself is user-supplied text; clients should render
  it as plain text rather than HTML.

## Host profile and discovery integration

The existing host owner profile (`GET /api/v1/hosts/me`), public profile
(`GET /api/v1/hosts/{host_id}`) and discovery (`GET /api/v1/hosts/available`)
responses include:

```json
{"average_rating": 4.5, "total_ratings": 2}
```

These are SQL-derived values from `host_ratings`, not writable columns or
client-provided totals. `total_ratings` counts all star ratings, including those
without text. Existing discovery filters, Redis availability checks, sorting,
list shape and pagination headers are preserved. Both fields are zero for an
unrated host. Existing create/update profile responses expose the same fields.

## Database and verification

The existing `737d233ea721` migration creates the table, UUID/FK fields, optional
review, SMALLINT rating check, timestamps, host/user indexes and unique call
index. An update trigger maintains `updated_at`. The SQLAlchemy model is
registered in `app.models` and matches the existing table; these APIs require no
additional migration.

Run against a migrated disposable PostgreSQL database whose name ends in `_test`.
Set `DATABASE_URL` and `CALLS_TEST_DATABASE_URL` to its URL, then:

```powershell
python -m alembic upgrade head
python -m pytest -p no:cacheprovider tests/test_host_rating_api.py tests/test_host_ratings_postgres.py tests/test_host.py tests/test_host_availability.py tests/test_host_localization.py tests/test_host_availability_localization.py tests/test_call_api.py tests/test_call_history.py tests/test_call_history_localization.py tests/test_call_termination.py tests/test_openapi_documentation.py tests/test_host_presence_localization.py tests/test_host_earnings_localization.py -q
```

The concurrency test commits its isolated call and rating to exercise separate
PostgreSQL connections. Dispose of the test database after the run. Do not use
the application database for this suite.

In Swagger (`/docs`), authorize as the caller, submit a rating for a connected
ended call, then inspect the public host summary and profile. Submitting the same
call again should return 409. Host and unrelated-user tokens must return 403.
