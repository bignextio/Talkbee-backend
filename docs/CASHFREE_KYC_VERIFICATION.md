# PAN and UPI verification (Cashfree Secure ID)

EmoTalker verifies a **host's** PAN (directly or through DigiLocker) and UPI ID (by penny drop) with Cashfree Secure ID, so hosts can be paid out. Normal users don't use these endpoints: an account without a host profile gets `403` from every one of them. It stores the results and combines them into an app-level KYC status.

**Every Cashfree call in this feature is billed.** The backend never retries one automatically, and it reuses a recent successful result instead of paying again.

Source of truth for the provider contract: Cashfree's verification OpenAPI spec, `https://www.cashfree.com/docs/openapi/vrs/vrsv2.yaml` (operations `VrsPanVerification`, `VrsUpiPennyDropCreateRequest` and the DigiLocker operations), checked on 2026-12-18.

## Architecture

| Layer | File | Responsibility |
|---|---|---|
| Routes | `app/api/routes/kyc_verification.py` | Authentication, host-only access (`get_current_host_user`), consent, input validation, rate limiting, HTTP mapping |
| Service | `app/services/kyc_verification_service.py` | Records, duplicate prevention, status mapping, KYC rules |
| Cashfree client | `app/services/cashfree_client.py` | One pooled `httpx.AsyncClient`, auth headers, error normalization, safe logging |
| Validation | `app/services/kyc_validation.py` | PAN/VPA/name normalization and masking |
| Name matching | `app/services/name_matching.py` | Internal name score (separate from Cashfree's) |
| Encryption | `app/services/kyc_crypto.py` | AES-256-GCM for PAN and bank account numbers, HMAC lookup hash |
| Models | `app/models/kyc_verification.py` | `pan_verifications`, `upi_verifications` |
| Schemas | `app/schemas/kyc_verification.py` | Request and response models with OpenAPI examples |

It reuses the existing pieces: `get_db`, `get_current_user` (Bearer JWT), `LocalizedHTTPException` and translations in all six languages, the Redis rate-limit Lua script from `report_rate_limit_service`, and Alembic. It adds no new database connection and no new dependency. `cryptography` already comes with `PyJWT[crypto]`.

### How a paid request runs

1. Check that the account has a host profile (a `hosts` row, active or not). Then check consent, validate input, and check the rate limit (Redis, per user and kind).
2. **Prepare** (one DB transaction):
   - Mark this user's own PENDING rows older than `CASHFREE_TIMEOUT + 60s` as `FAILED` (`stale_pending`).
   - PAN only: refuse a PAN that is already VERIFIED on another account (`409`).
   - Reuse a matching success from the last `KYC_RESULT_REUSE_DAYS` days, with no provider call.
   - Otherwise insert a `PENDING` row and commit. A partial unique index allows one PENDING direct-PAN row and one PENDING UPI row per user. A concurrent second request gets `409` before anything is paid.
3. **Call Cashfree** once. Timeouts and 5xx responses are never retried.
4. **Finalize**: map the provider status, compute the name match, store a sanitized response, and commit.

If the provider call succeeds but finalizing fails, the API returns `503`. The row stays `PENDING` and later expires as `FAILED`; it never becomes a success.

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `CASHFREE_CLIENT_ID` | empty | From the Cashfree Merchant Dashboard (Secure ID → Developers). |
| `CASHFREE_CLIENT_SECRET` | empty | Secret. Never logged or returned. |
| `CASHFREE_API_VERSION` | `2024-12-01` | Sent as `x-api-version`. |
| `CASHFREE_ENV` | `sandbox` | `sandbox` → `https://sandbox.cashfree.com/verification`, `production` → `https://api.cashfree.com/verification`. |
| `CASHFREE_TIMEOUT` | `30` | Seconds per request. |
| `CASHFREE_UPI_CONSENT_PURPOSE` | `Verify host UPI ID for EmoTalker payouts` | Consent purpose sent with each UPI penny drop; 20–100 characters, plain words. |
| `CASHFREE_DIGILOCKER_REDIRECT_URL` | empty | Optional page DigiLocker sends the customer back to. |
| `PAN_NAME_MATCH_THRESHOLD` | `80` | Internal score needed for `MATCH`. |
| `UPI_NAME_MATCH_THRESHOLD` | `80` | Same for UPI, and for PAN-name vs bank-name in the KYC status. |
| `KYC_ENCRYPTION_KEY` | empty | **Required.** 64 hex characters (`openssl rand -hex 32`). Encrypts stored PAN and bank account numbers. Losing it makes them unreadable; changing it breaks duplicate detection for older rows. |
| `KYC_VERIFICATION_RATE_LIMIT_MAX_REQUESTS` | `5` | Paid requests per user per kind (pan, upi, digilocker) per window. |
| `KYC_VERIFICATION_RATE_LIMIT_WINDOW_SECONDS` | `3600` | |
| `KYC_RESULT_REUSE_DAYS` | `30` | `0` turns reuse off. |

If the credentials or `KYC_ENCRYPTION_KEY` are missing, every endpoint answers `503` and nothing is sent to Cashfree. Redis is required for the rate limit. If it is unavailable, the endpoints fail closed with `503`.

## Endpoints

All endpoints need `Authorization: Bearer <access token>` for an account **with a host profile**, and accept `Accept-Language` (`en`, `ml`, `kn`, `hi`, `ta`, `te`). Success bodies look like `{"success": true, "data": {...}}`. Error bodies are `{"detail": "<localized message>"}`.

| Method | Path | Paid | Purpose |
|---|---|---|---|
| POST | `/api/v1/verification/pan` | yes | Direct PAN verification |
| POST | `/api/v1/verification/pan/digilocker` | yes | Start a DigiLocker PAN session |
| GET | `/api/v1/verification/pan/digilocker/{verification_id}/status` | no* | Refresh the session status |
| GET | `/api/v1/verification/pan/digilocker/{verification_id}/document` | no* | Fetch the shared PAN and finish |
| POST | `/api/v1/verification/upi` | yes | UPI penny drop |
| GET | `/api/v1/verification/upi/history` | no | Paginated history |
| GET | `/api/v1/verification/upi/{verification_id}` | no | One stored result |
| GET | `/api/v1/verification/kyc/status` | no | Combined status |

\* DigiLocker billing is per session. Confirm the pricing with Cashfree.

A `verification_id` that belongs to another user returns the same `404` as one that doesn't exist.

### POST /api/v1/verification/pan

Cashfree: `POST /pan` with `{"pan", "name"}`. This endpoint has no idempotency key, so the backend's PENDING lock and result reuse are the only duplicate protection.

```bash
curl -X POST "$API/api/v1/verification/pan" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"pan": "ABCDE1234F", "customer_name": "John Snow", "consent": true}'
```

```json
{"success": true, "data": {
  "verification_id": "pan_4f9c1e0d2b6a4d6f9a3e1c2b7d8e9f01",
  "verification_method": "DIRECT", "status": "VERIFIED", "provider_status": "VALID",
  "masked_pan": "XXXXXX234F", "category": "Individual", "aadhaar_linked": true,
  "name_match": {"customer_name": "John Snow", "registered_name": "JOHN SNOW", "match_score": 100, "match_result": "EXACT_MATCH"},
  "provider_name_match": {"score": "100.00", "result": "DIRECT_MATCH"},
  "error_code": null, "reused": false,
  "verified_at": "2026-12-18T10:00:00Z", "created_at": "2026-12-18T09:59:58Z"}}
```

How Cashfree's response maps to `status`:
- `valid: true` with `pan_status` `VALID` (or missing) → `VERIFIED`.
- `valid: false`, or `pan_status` `INVALID`, `DELETED` or `DEACTIVATED` → `INVALID`.
- Anything else → `FAILED` (`unknown_provider_status`).

`aadhaar_linked` comes from `aadhaar_seeding_status`: `Y` → true, `R`/`N` → false, otherwise null.

### DigiLocker

```bash
curl -X POST "$API/api/v1/verification/pan/digilocker" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"consent": true, "customer_name": "John Snow"}'
# -> data.authorization_url: open it for the customer

curl "$API/api/v1/verification/pan/digilocker/$VID/status"   -H "Authorization: Bearer $TOKEN"
curl "$API/api/v1/verification/pan/digilocker/$VID/document" -H "Authorization: Bearer $TOKEN"
```

Cashfree calls:
- `POST /digilocker` with `document_requested: ["PAN"]`, `purpose` and `company_name` (at most 50 characters each), and `redirect_url` if configured.
- `GET /digilocker?verification_id=`.
- `GET /digilocker/document/PAN?verification_id=`.

How the session status maps:

| Cashfree | Our `status` |
|---|---|
| `PENDING` | `PENDING` |
| `AUTHENTICATED` | `PENDING` (`provider_status` `AUTHENTICATED`; fetch the document next) |
| `EXPIRED` | `EXPIRED` |
| `CONSENT_DENIED` | `CANCELLED` |
| anything else | `PENDING` (never a success) |

How the document call maps:
- `200` with `status: SUCCESS` → `VERIFIED`.
- `202 validation_pending` → still `PENDING`.
- `400 consent_not_granted` → `CANCELLED` (`409`).
- `400 url_expired` or `session_expired` → `EXPIRED` (`410`).
- `400 user_detail_mismatch` → `FAILED` (`422`).

Only the masked PAN, the name on the PAN and the PAN type are kept. The XML/PDF links, date of birth and gender are never stored or returned.

### POST /api/v1/verification/upi

Cashfree: `POST /upi/penny-drop`. The request the backend sends:

```json
{
  "verification_id": "upi_<32 hex>",
  "vpa": "john@okaxis",
  "name": "John Snow",
  "merchant_user_id": "<user uuid>",
  "user_consent": {
    "obtained": true,
    "type": "EXPLICIT",
    "timestamp": "2026-12-18T10:05:07Z",
    "purpose": "Verify host UPI ID for EmoTalker payouts"
  }
}
```

- `timestamp` is when our server recorded the customer's consent. It's in UTC, and Cashfree requires it to be within 5 minutes of the call.
- `purpose` comes from `CASHFREE_UPI_CONSENT_PURPOSE` (default `Verify host UPI ID for EmoTalker payouts`, 20–100 characters). Use plain words: Cashfree rejected an underscore-joined value with `400 purpose_value_invalid`, even though its docs list `_` as allowed.
- `verification_id` is unique per request. Cashfree rejects a reused one with `409`, and the docs say to retry a `502` with a new one, which happens only if the customer submits again.

```bash
curl -X POST "$API/api/v1/verification/upi" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"vpa": "john@okaxis", "customer_name": "John Snow", "consent": true}'
```

- Cashfree `status` is one of `VALID`, `INVALID` or `ACCOUNT_BLOCKED`, and each is stored as is and returned with HTTP 200. Anything else → `FAILED`.
- Cashfree charges for all three outcomes.
- The bank account number is encrypted, and only `masked_bank_account` is returned.

### GET /api/v1/verification/upi/history and /upi/{verification_id}

```bash
curl "$API/api/v1/verification/upi/history?page=1&page_size=20&status=VALID&from_date=2026-12-01&to_date=2026-12-31" \
  -H "Authorization: Bearer $TOKEN"
curl "$API/api/v1/verification/upi/$VID" -H "Authorization: Bearer $TOKEN"
```

### GET /api/v1/verification/kyc/status

```bash
curl "$API/api/v1/verification/kyc/status" -H "Authorization: Bearer $TOKEN"
```

Rules, checked in order:

| `kyc_status` | When |
|---|---|
| `VERIFIED` | PAN `VERIFIED` and UPI `VALID`, both internal name matches `MATCH`/`EXACT_MATCH`, and the PAN name matches the bank account name |
| `PARTIALLY_VERIFIED` | At least one of PAN `VERIFIED` / UPI `VALID` |
| `PENDING` | The latest attempt is still pending |
| `NOT_VERIFIED` | Attempts exist but none succeeded |
| `NOT_STARTED` | No attempts |

This is EmoTalker's own status. It is **not** a regulatory KYC decision: PAN plus UPI does not by itself satisfy every legal KYC requirement (for example, video KYC or address proof under RBI's KYC Master Direction).

## Name matching

- Names are compared without case, punctuation, accents or titles (`MR`, `SHRI`, ...).
- Word order doesn't matter, an initial counts as a match for the full name, and an extra middle name costs a little.
- Results:
  - `EXACT_MATCH` (100)
  - `MATCH` (at or above the threshold)
  - `PARTIAL_MATCH` (50 to the threshold)
  - `NO_MATCH` (below 50)
  - `UNAVAILABLE` (no provider name, or the verification failed)
- Cashfree's own result (`DIRECT_MATCH`, `GOOD_PARTIAL_MATCH`, ...) is stored separately as `provider_name_match` and is never combined with ours.
- A fuzzy match never approves anything on its own.

## Errors

| HTTP | `detail` key | When |
|---|---|---|
| 401 | `auth.unauthorized` | Missing or invalid token |
| 403 | `verification.host_only` | The account has no host profile (normal users) |
| 404 | `verification.not_found` | Unknown ID, or another user's |
| 409 | `verification.in_progress` | A paid request is already running; Cashfree `409` / `verification_already_under_process` |
| 409 | `verification.pan_already_linked` | The PAN is VERIFIED on another account |
| 409 | `verification.consent_denied` / `verification.session_closed` | DigiLocker consent denied / session finished |
| 410 | `verification.session_expired` | DigiLocker URL or session expired |
| 422 | `verification.consent_required` | `consent` is not `true` |
| 422 | `verification.invalid_pan` / `invalid_vpa` / `invalid_name` | Bad input (ours, or Cashfree `pan_*` / `vpa_value_invalid`) |
| 422 | `verification.rejected` | Cashfree `fraud_account`, `user_detail_mismatch` |
| 429 | `verification.rate_limited` | Our per-user limit (`Retry-After`) |
| 429 | `verification.provider_rate_limited` | Cashfree `too_many_requests_*` |
| 502 | `verification.provider_failed` | Cashfree 5xx, bank offline, malformed response |
| 503 | `verification.provider_unavailable` | Cashfree `401` (bad credentials), `403 ip_validation_failed` (IP not whitelisted) or signature missing, `400` from our side (e.g. consent timestamp out of range), `422 insufficient_balance` |
| 503 | `verification.not_configured` / `rate_limit_unavailable` / `storage_unavailable` | Our configuration, Redis or the database |
| 504 | `verification.provider_timeout` | No answer within `CASHFREE_TIMEOUT` |

The Cashfree error code is stored in the row's `error_code`. Logs show the HTTP status, type and code only: never the provider message (it can contain the caller's IP), the PAN, the bank account number, the secret or the headers.

## Data stored

**`pan_verifications`**
- Method, status, provider status.
- The name the customer gave, and the registered name.
- The PAN, encrypted (AES-256-GCM), plus an HMAC lookup hash and the masked PAN.
- Category, Aadhaar linkage, both name-match results, Cashfree `reference_id`.
- A sanitized response. It never includes the PAN, the names (those have their own columns), document links, date of birth or gender.
- Consent flag and UTC timestamp, error code.

**`upi_verifications`**
- VPA, the name the customer gave, the name at the bank, IFSC and branch details, UTR.
- The bank account number, encrypted, plus the masked version.
- Consent flag, timestamp and the purpose sent to Cashfree.

Both tables have check constraints on status values, `consent_given` and the name-match result. `user_id` has `ON DELETE CASCADE`; EmoTalker's account deletion is a soft delete, so rows stay until the user row is purged.

## Database migration

`migrations/versions/20261218_0002_cashfree_kyc_verifications.py` (revision `20261218_0002`, down revision `61606e2aa79a`):
- Creates both tables, their indexes and the partial unique "one PENDING per user" indexes.
- Skips a table that already exists.
- Downgrade drops both tables.

```bash
alembic upgrade head      # Coolify runs this on deploy
```

## Tests

```bash
# Unit tests: no DB, no network
pytest tests/test_kyc_verification_unit.py

# API tests against a migrated local PostgreSQL *_test database (Cashfree is mocked)
CALLS_TEST_DATABASE_URL=postgresql+psycopg://localhost/talkbee_kyc_test \
  pytest tests/test_kyc_verification_api.py
```

Cashfree is always replaced with `httpx.MockTransport`. No test makes a real (paid) request.

## Sandbox setup

1. Cashfree Merchant Dashboard → switch to **Test** → Secure ID → Developers → API Keys. Generate a client ID and secret.
2. Whitelist the backend's outbound IP for Secure ID (Developers → Whitelisting). Requests from other IPs fail with `403 ip_validation_failed`.
3. Set `CASHFREE_ENV=sandbox`, the two credentials, and `KYC_ENCRYPTION_KEY`.
4. Use Cashfree's published sandbox test data (for example the test VPAs and PANs in their docs) for manual checks. The code does not hard-code any test values.

## Production setup and deployment checklist

- [ ] Secure ID is activated for production in Cashfree, with PAN, DigiLocker and UPI penny drop enabled for the account.
- [ ] Production client ID/secret are in Coolify (`CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET`). Test credentials in production fail with `x-client-secret_value_invalid`.
- [ ] `CASHFREE_ENV=production`.
- [ ] The server's **static outbound IP** is whitelisted in the production dashboard.
- [ ] If Public Key (signature) authentication is turned on in the dashboard, note that `x-cf-signature` is **not implemented**. Leave it off or extend the client first.
- [ ] The Secure ID wallet has enough balance; low balance shows as `503` with `insufficient_balance` in the logs.
- [ ] `KYC_ENCRYPTION_KEY` is generated once, stored in the secret manager and backed up.
- [ ] `CASHFREE_DIGILOCKER_REDIRECT_URL` points to an HTTPS page in the app or website, if a redirect is wanted.
- [ ] `alembic upgrade head` ran, and `alembic current` shows `20261218_0002`.
- [ ] Redis is reachable (rate limiting is required).
- [ ] The app's consent screen shows the customer what is checked and why before it sends `consent: true`.

## Limitations

- **No UPI status lookup.** Cashfree documents no status endpoint for UPI penny drop, so the create response is the only result. After a timeout the outcome is unknown: the row is `FAILED` (`provider_timeout`), and the customer has to submit again, which is a new paid request.
- **Direct PAN has no idempotency key.** Cashfree's `/pan` takes no `verification_id`. A timeout after Cashfree processed the request can't be reconciled automatically. `GET /pan/{reference_id}` exists, but a timeout returns no `reference_id`.
- **Webhooks** for DigiLocker are not used; the app polls the status endpoint.
- **`x-cf-signature`** (Public Key authentication) is not implemented.
- **Field names checked against the spec only:** the PAN response fields (`pan_status`, `registered_name`, ...) come from the spec's schema, but one example in it uses `status_code`. Check against a live sandbox response before go-live.
- **Undocumented UPI codes:** Cashfree documents no exact error code for a consent timestamp outside the ±5-minute window. Any `400` that isn't an input error is treated as a server-side problem (`503`).
- **Other verifications are out of scope:** PAN 360 / PAN Lite, bank-account penny drop and Aadhaar.
