# Account deletion API

Used by the public page https://emotalker.com/delete-account.html (Google Play's "Delete account URL") and by the app.

Deleting **does not erase records**. The account is deactivated (`users.is_active = false`), so it can't sign in, its host profile is hidden and it can't be called. All refresh tokens are revoked and unused coins are cancelled with a `debit` ledger entry. The account is kept until `users.purge_after` (default 3 years, `ACCOUNT_DELETION_RETENTION_DAYS`) for legal, fraud and tax purposes. After that, `python -m app.workers.account_purge_worker` anonymises the name, email, Google ID and photos, unless `users.legal_hold` is true. Wallet, payment and call rows are never deleted.

## Endpoints

| Method | Path | Auth | Body | Success |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/account-deletion/request` | none | `{"email": "you@gmail.com"}` | 202 `{"status":"sent_if_exists","resend_after":60}` |
| POST | `/api/v1/account-deletion/confirm` | none | `{"email": "you@gmail.com", "otp": "123456"}` | 200 `{"success":true,"status":"deleted"}` |
| DELETE | `/api/v1/account` | Bearer | none | 200 `{"success":true,"status":"deleted"}` |

- `/request` always answers 202 with the same body, so it never reveals whether an email has an account. The code is emailed only to active accounts.
- Codes: 6 digits, HMAC-hashed in `account_deletion_otps`, valid 10 minutes, 5 tries. A new request cancels older codes.
- Errors: 422 invalid email or code format; 400 `{"error":"invalid_or_expired","attempts_left":n}`; 429 `{"error":"rate_limited","retry_after":s}` with `Retry-After`.
- Limits: 3 code requests per email and 10 per IP per hour, 60 s between resends (answered with 202, nothing sent), 20 confirms per IP per hour.
- Every request, failed code, deletion and purge is written to `account_deletion_events`.

## Configuration

| Variable | Default | Notes |
| --- | --- | --- |
| `RESEND_API_KEY` | empty | Resend API key. Empty means emails are logged, not sent. |
| `MAIL_FROM` | `EmoTalker <no-reply@emotalker.com>` | `emotalker.com` must be verified in Resend. |
| `MAIL_REPLY_TO` | `info@bignext.io` | |
| `ACCOUNT_DELETION_OTP_SECRET` | derived from `JWT_SECRET_KEY` | Set a separate long random value. |
| `ACCOUNT_DELETION_RETENTION_DAYS` | `1095` | Must match the website text (3 years). |
| `ACCOUNT_DELETION_ALLOWED_ORIGINS` | `https://emotalker.com,https://www.emotalker.com` | Added to CORS. |
| `ACCOUNT_DELETION_TRUSTED_PROXIES` | private ranges | Proxies whose `X-Forwarded-For` is trusted for rate limits. |

Apply Alembic revision `20261216_0002` before starting the new code. Schedule `python -m app.workers.account_purge_worker` once a day.
