# Global pricing, rupee earnings and host payouts

## Pricing

Every host charges the same price, set in `.env`:

| Variable | Default | Meaning |
|---|---|---|
| `CALL_AUDIO_COINS_PER_MINUTE` | 10 | Audio price per minute |
| `CALL_VIDEO_COINS_PER_MINUTE` | 20 | Video price per minute |
| `COIN_VALUE_PAISE` | 100 | Value of one coin (100 = ₹1), so 10 coins/min = ₹10/min |
| `HOST_EARNINGS_PERCENT` | 50 | Host's share of each billed minute |
| `HOST_EARNINGS_HOLD_DAYS` | 7 | Days before a minute's earnings can be withdrawn |

- **Where the price comes from:** calls take their price from these settings when they start. The price is stored on the call, so changing it later doesn't affect calls in progress.
- **Host rate fields:** `audio_coins_per_minute` and `video_coins_per_minute` on `POST/PATCH /api/v1/hosts/me` are still accepted, so older app versions don't break, but they are ignored. Host responses always show the global prices.
- **The pricing endpoint:** `GET /api/v1/pricing` returns the prices in coins and rupees. Host accounts also get what they earn per minute and the hold period.

## Earnings in rupees

Each billed minute records the host's share in paise in `host_earnings.amount_paise`, so nothing is lost to rounding. For example, 15 coins at 50% gives ₹7.50. The old coin column is still filled for older app versions.

An earning becomes available at `available_at`, which is the billing time plus `HOST_EARNINGS_HOLD_DAYS`.

`GET /api/v1/hosts/me/earnings` returns these balances, in paise and in rupees:

- **total earned:** everything the host has ever earned.
- **on hold:** earnings still inside the hold period.
- **available:** earnings past the hold period, minus payouts that are open or paid.
- **in payout:** payouts waiting for approval or being transferred.
- **withdrawn:** payouts that have been paid.

The response also keeps the old coin fields.

Migration `20261221_0001` adds the new columns and backfills existing earnings at ₹1 per coin, with a 7-day hold counted from when they were created.

## Payouts

A host can request a payout when all of these are true:

- `kyc_status` is `VERIFIED` (PAN and UPI both verified, with matching names).
- The available balance is at least `PAYOUT_MIN_AMOUNT_INR` (₹500).
- The host has no other open payout.

The money goes to the host's verified UPI ID through Cashfree Payouts, after an admin approves the request.

```
PENDING_APPROVAL --admin approve--> PROCESSING --Cashfree--> PAID
       |                                 |                    |
       +--> REJECTED (admin)             +--> FAILED          +--> REVERSED
       +--> CANCELLED (host)             +--> REVERSED
```

- **Which payouts reduce the balance:** `PENDING_APPROVAL`, `PROCESSING` and `PAID` payouts count against the host's balance. `FAILED`, `REJECTED`, `CANCELLED` and `REVERSED` payouts return the money automatically.
- **When a payout counts as paid:** only when Cashfree reports `SUCCESS` with status code `COMPLETED`. `SUCCESS` with `SENT_TO_BENEFICIARY` stays `PROCESSING`, because the bank can still reverse it.
- **No double sending:** approving moves the payout to `PROCESSING` and commits that before Cashfree is called. A timeout or 5xx leaves it `PROCESSING`, and it is settled by a status check, never by sending the transfer again.
- **A transfer Cashfree never received:** if Cashfree still has no record of the transfer 15 minutes after it was sent, the payout becomes `FAILED`.

### Host API (Bearer user token, host accounts)

| Method | Path | |
|---|---|---|
| GET | `/api/v1/hosts/me/payouts/overview` | Balances, limits, masked UPI ID, `can_request` and `blocked_reason` |
| POST | `/api/v1/hosts/me/payouts` | Request a payout. `{"amount_inr": "750.00"}`, or `{}` for the whole balance (up to the maximum) |
| GET | `/api/v1/hosts/me/payouts` | List payouts (`page`, `page_size`) |
| GET | `/api/v1/hosts/me/payouts/{id}` | One payout. While `PROCESSING`, its status is refreshed from Cashfree at most once a minute |
| POST | `/api/v1/hosts/me/payouts/{id}/cancel` | Cancel a payout that is still `PENDING_APPROVAL` |

### Admin API (admin token; `payouts.read` / `payouts.manage`, granted to super_admin and finance)

| Method | Path | |
|---|---|---|
| GET | `/api/v1/admin/payouts?status=PENDING_APPROVAL` | Review queue |
| GET | `/api/v1/admin/payouts/{id}` | Full details, including the full UPI ID and Cashfree state |
| POST | `/api/v1/admin/payouts/{id}/approve` | Approve and send the money (audited) |
| POST | `/api/v1/admin/payouts/{id}/reject` | `{"reason": "..."}`. The host sees the reason (audited) |
| POST | `/api/v1/admin/payouts/{id}/refresh` | Re-check the transfer with Cashfree |

### Cashfree setup

1. **Enable Payouts:** turn on Cashfree **Payouts** and create its API keys. These are separate from the Secure ID verification keys.
   - Set `CASHFREE_PAYOUT_CLIENT_ID`, `CASHFREE_PAYOUT_CLIENT_SECRET` and `CASHFREE_PAYOUT_ENV`.
2. **Allow the server to connect:** in Payouts, whitelist the server's outbound IP.
   - Alternatively, download the 2FA public key and set `CASHFREE_PAYOUT_PUBLIC_KEY`.
3. **Add the webhook:** go to **Payouts → Developers → Webhooks**.
   - Add `https://<api-host>/api/v1/webhooks/cashfree/payouts`.
   - Choose version **V2**.
   - The webhook is verified with the Payouts client secret.
4. **Fund the account:** add money to the Payouts account balance.
5. **Turn it on:** set `PAYOUTS_ENABLED=true`.

### Unconfirmed against Cashfree's docs; check in sandbox first

- **Request shape:** the request body for a transfer straight to a UPI ID, with no saved beneficiary, is `beneficiary_details.beneficiary_name` plus `beneficiary_instrument_details.vpa`.
- **Error format:** the format of Cashfree's error responses. The code reads `code`, or `subCode` as a fallback.
