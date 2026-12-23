# Bank account verification (Cashfree Reverse Penny Drop)

With Reverse Penny Drop (RPD), the host pays Rs 1 from their own UPI app.
Cashfree reports which account paid (account number, IFSC, holder name, UPI
ID) and refunds the rupee within 48 hours.

This replaces entering a UPI ID and name (UPI penny drop) in the app. A
successful check that names a UPI ID becomes the host's **payout account**:
payouts go to the UPI ID the Rs 1 was paid from, and the PAN name must match
the account holder name. Hosts already verified by UPI ID stay verified.

> **Cashfree must enable Reverse Penny Drop** on the production Secure ID
> account. Cashfree lists it only for MCC 7322, 6012, 6211 and 6300 and not
> for online gaming or e-commerce, so confirm eligibility with them first.

Source of truth: Cashfree's "Create Reverse Penny Drop Request"
(`POST /verification/reverse-penny-drop`) and "Get Reverse Penny Drop Request
Details" (`GET /verification/remitter/status`), checked on 2026-12-23.

## Flow

1. App: `POST /api/v1/bank-verification` with `{"consent": true}`. The backend
   records the request, then calls Cashfree once (never retried) with our
   `verification_id` and the host's verified PAN name. The answer has
   `payment`: UPI deep links (`upi_link`, `gpay`, `phonepe`, `paytm`, `bhim`),
   a base64 PNG `qr_code` and `valid_until` (10 minutes). If a payable request
   is already open it is returned with `reused: true`. An expired one is first
   checked with Cashfree (in case it was paid at the last minute), then closed.
2. The host pays Rs 1 in their UPI app.
3. App polls `GET /api/v1/bank-verification/{id}/refresh` (every 5 s or
   slower) until `is_final`, or `status` is no longer `CREATED`.
4. On `SUCCESS` with a UPI ID and a name matching the PAN, `kyc_status`
   becomes `VERIFIED` and `payout_account` (method `BANK_ACCOUNT`) is set.

## Pieces

| Piece | File |
|---|---|
| Model, table `bank_verifications` | `app/models/bank_verification.py`, migration `20261223_0002` |
| Cashfree call, retries, parsing, storage | `app/services/bank_verification_service.py` |
| Host endpoints | `app/api/routes/bank_verification.py` |
| Admin endpoints | `app/api/routes/admin_bank_verifications.py` |
| Schemas | `app/schemas/bank_verification.py` |

It reuses the Secure ID client (`CashfreeClient`), the KYC encryption key, the
host-only rule and the verification error messages.

## Endpoints

| Endpoint | Who | What |
|---|---|---|
| `POST /api/v1/bank-verification` | hosts | Start (or reuse) a request; returns the payment links. Counted in the KYC rate limit. |
| `GET /api/v1/bank-verification/{verification_id}` | the host who owns it | Stored result. Does not call Cashfree. |
| `GET /api/v1/bank-verification/{verification_id}/refresh` | the host who owns it | Calls Cashfree, stores and returns the result. Rate limited per user. |
| `GET /api/v1/admin/bank-verifications` | `bank_verifications.read` (super admin, finance) | List, filter by `user_id` and `status`, paged. |
| `GET /api/v1/admin/bank-verifications/{verification_id}` | `bank_verifications.read` | One verification with its user. Audited. |

Another user's verification ID answers 404, the same as an unknown one.
Non-hosts get 403.

Refresh skips Cashfree (and answers `refreshed: false`) once nothing can
change: `FAILURE`, `EXPIRED`, or `SUCCESS` with the refund `TRANSFER_SUCCESS`
or `FAILED`.

## Statuses

| `status` | Badge | Meaning |
|---|---|---|
| `CREATED` | Waiting for payment (info) | Created, no payment yet |
| `SUCCESS` | Verified (success) | Paid; bank details known |
| `FAILURE` | Failed (danger) | Payment failed |
| `EXPIRED` | Expired (neutral) | Not paid within 10 minutes |

| `reversal_status` | Badge |
|---|---|
| `PENDING` | Refund pending (warning) |
| `TRANSFER_INITIATED` | Refund initiated (info) |
| `TRANSFER_SUCCESS` | Refunded (success) |
| `FAILED` | Refund failed (danger) |

Responses carry `status_display` / `reversal_display` with `label` and
`tone` (`success`, `warning`, `danger`, `info`, `neutral`) for the app and
admin panel. Cashfree documents no fixed values for `name_match_result` and
`account_type`; they are passed through as sent.

## Errors

| Cashfree | Our answer | Stored status |
|---|---|---|
| timeout / network error | retried, then 504 / 502 | unchanged, `error_code` set |
| 429, 5xx | retried, then 429 / 502 | unchanged |
| 400 `invalid_request` (unknown ID) | 404 | unchanged |
| 400/401/403 credentials, test keys, IP whitelist | 503 (logged as an error) | unchanged |
| unknown status value | stored fields kept, `error_code=unknown_provider_value` | unchanged |
| answer for a different `verification_id` / `ref_id` | 502, nothing stored | unchanged |

## Data protection

The bank account number is encrypted with `KYC_ENCRYPTION_KEY` (context
`bank-account`) and only its last 4 digits are ever returned. Account
numbers, UPI IDs and credentials are never logged; logs carry the
verification ID and Cashfree's error code only.

## Settings

| Variable | Default | |
|---|---|---|
| `CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET` | empty | Secure ID keys (same as PAN/UPI) |
| `CASHFREE_ENV` | `sandbox` | `production` uses `https://api.cashfree.com/verification` |
| `KYC_ENCRYPTION_KEY` | empty | Required; without it refresh answers 503 |
| `BANK_VERIFICATION_REFRESH_RATE_LIMIT_MAX_REQUESTS` | 20 | per user and window |
| `BANK_VERIFICATION_REFRESH_RATE_LIMIT_WINDOW_SECONDS` | 600 | |
| `BANK_VERIFICATION_STATUS_RETRIES` | 2 | extra attempts after timeout, 429 or 5xx |
