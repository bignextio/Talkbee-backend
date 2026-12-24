# Referral & Rewards program

Marketing campaigns (QR codes, influencers and so on) have their own codes,
rewards and rules: see `MARKETING_CAMPAIGNS.md`. This page covers friends'
(organic) referrals, which campaigns never change.

This builds on the original referral system (`docs/referrals-api.md`). Codes,
tables, the wallet ledger and the old `/referrals/*` endpoints are unchanged.
There is no second wallet: every reward is an ordinary `credit` row in
`wallet_transactions`, linked from `referral_rewards`.

## How it works

```
Referrer shares  https://emotalker.com/go/ref/A1B2C3D4E5
        │
        ▼  Cloudflare Worker (emotalker.com/go/ref/*)
        │   Android → Play Store, referrer=utm_source=referral&utm_medium=app_invite&referral_code=A1B2C3D4E5
        │   other   → https://emotalker.com/
        │   POST /api/v1/referrals/link-opened   (click count only, never an install)
        ▼
App first launch reads the Play install referrer
        ▼
POST /api/v1/auth/google {"id_token": "...", "install_referral_code": "A1B2C3D4E5"}
        │   new account only; validated on the server; a bad code is ignored, sign-in never fails
        ▼
referrals.status = registered   (or the user types the code later: POST /api/v1/referrals/claim)
        ▼
Qualifying activity (admin setting), within qualification_window_days:
   paid_call_purchased_coins  first completed call ≥ min_call_seconds that spent non-promotional coins (default)
   paid_call                  same, welcome-bonus coins also count
   first_purchase             first coin purchase (checked by the offer worker)
        ▼
Fraud signals?  yes → status qualified, held for admin approve/reject
                no  → both wallets credited once → status rewarded, in-app notification
        ▼
Never qualified in time → status expired (offer worker)
```

Statuses: `registered` → `qualified` (only while held for review) → `rewarded`;
or `rejected` (admin) / `expired`. The app shows `registered` as "pending" and
never shows fraud flags or rejection reasons.

## Exactly-once rewards

* The billing worker calls `reward_qualified_call` after a call is reconciled.
  It locks the call and the referral row, then both wallets in UUID order.
* Both credits, both `referral_rewards` rows, events, notifications and the
  status change happen in one savepoint: all or nothing.
* Idempotency keys `referral:<id>:referrer|referred`, unique
  `(referral_id, reward_type)` and the immutable ledger stop any second credit,
  including a repeated admin approval (409).
* Reward amounts are read from settings at credit time.

## Fraud controls

Checked when a referral is attributed:

| Control | Effect |
| --- | --- |
| Self-referral, second referral for an account, claim after paid activity | refused (existing rules) |
| Same Google account referred before (hashed identity, survives re-registration) | refused |
| Referrer account younger than `minimum_account_age_days`, or over `max_referrals_per_user` | refused with the same "invalid code" message as an unknown code |
| Program off or outside campaign dates | refused (403) |
| More than `max_attributions_per_ip_per_day` from one network (keyed hash of IP, purged after 30 days) | flagged: reward held for review |
| More than `max_referrals_per_referrer_per_day` | flagged: reward held for review |

Devices are never the sole reason to reject anyone: velocity signals only hold
the reward for an admin, who approves or rejects it.

## Settings (admin-editable, table `referral_settings`)

| Field | Seeded | Notes |
| --- | --- | --- |
| `enabled` | true | Off stops new referrals; existing ones can still qualify |
| `referrer_reward_coins` / `referred_user_reward_coins` | `REFERRAL_REFERRER_COINS` / `REFERRAL_REFERRED_COINS` (100 / 50) | |
| `qualification_event` | `paid_call_purchased_coins` | see above |
| `min_call_seconds` | `REFERRAL_MIN_CALL_SECONDS` (60) | |
| `claim_window_hours` | `REFERRAL_CLAIM_WINDOW_HOURS` (24) | applies to new signups |
| `qualification_window_days` | 30 | |
| `max_referrals_per_user` | 50 | null = unlimited |
| `minimum_account_age_days` | 0 | referrer age |
| `campaign_start_at` / `campaign_end_at` | null | |
| `max_attributions_per_ip_per_day` / `max_referrals_per_referrer_per_day` | 5 / 10 | review thresholds |

The env values only seed the row in migration `20261221_0004`; after that,
change values in the admin panel.

## App API (`/api/v1/referrals`, Bearer access token)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/me` | Code, link, localized share message, reward config, stats, claim state |
| GET | `/history?page=1&limit=20` | Referrals with simple status, friend's first name, coins earned |
| POST | `/validate` | `{"referral_code":"A1B2C3D4E5"}` → `{"valid":true,"referrer_name":"Ravi"}` |
| POST | `/claim` | Enter a friend's code during the claim window (201) |
| POST | `/share-events` | `{"channel":"whatsapp"}` analytics only |
| POST | `/link-opened` | Worker only, header `X-Referral-Worker-Secret` |

`/validate`, `/claim` and `/share-events` are limited per user
(`REFERRAL_RATE_LIMIT_MAX_REQUESTS` per `REFERRAL_RATE_LIMIT_WINDOW_SECONDS`,
Redis key `talkbee:referral:<kind>:<user_id>`).

`GET /me` sample:

```json
{"success": true, "data": {
  "referral_code": "A1B2C3D4E5",
  "referral_link": "https://emotalker.com/go/ref/A1B2C3D4E5",
  "is_active": true,
  "share_message": "Join me on EmoTalker! Sign up with my link and get 50 bonus coins: https://emotalker.com/go/ref/A1B2C3D4E5",
  "program": {"enabled": true, "referrer_reward_coins": 100, "referred_user_reward_coins": 50,
              "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60,
              "qualification_window_days": 30, "campaign_end_at": null},
  "stats": {"total_referrals": 3, "pending_referrals": 1, "rewarded_referrals": 2,
            "unsuccessful_referrals": 0, "coins_earned": 200},
  "claim": {"can_claim": false, "claim_expires_at": null, "referred_by_code": null, "referred_status": null}
}}
```

Sign-in adds an optional `install_referral_code` to `POST /api/v1/auth/google`.
It is used only for new accounts and is lenient. The strict `referral_code`
field keeps its old behavior: invalid codes fail sign-in.

## Admin API (`/api/v1/admin/referrals`)

Permissions: `referrals.read` (super admin, finance) and `referrals.manage` (super admin).

| Method | Path | Purpose |
| --- | --- | --- |
| GET / PATCH | `/settings` | Read or change settings (audited, partial update) |
| GET | `/stats?date_from&date_to` | Funnel, daily series, top referrers (≤ 366 days) |
| GET | `?search&status&flagged&source&date_from&date_to&page&limit&sort_by&sort_order` | List |
| GET | `/export.csv` | Same filters, formula-safe CSV, audited |
| GET | `/{id}` | Detail with rewards, wallet transactions and events |
| POST | `/{id}/approve` | Release a held referral, credits once (audited) |
| POST | `/{id}/reject` | `{"reason":"duplicate_device"}` for any unrewarded referral (audited) |

## Analytics events (`referral_events`)

`link_created` (once per user), `link_shared`, `link_opened` (Worker click), `first_open` (campaign installs, once per install),
`install_attributed` (install referrer at signup), `registration_completed`,
`qualified`, `reward_credited`, `rejected`, `expired`. A click is never counted as an install.

## Notifications

`referral.reward_credited` outbox events reach the user through the existing
WebSocket path, localized in all six languages. The backend does not send FCM
push messages, so a user who is not connected sees the reward in the wallet
and history the next time they open the app.

## Background jobs

The offer worker (`python -m app.workers.offer_worker`) runs, every tick:
first-purchase qualification, campaign registration qualification, expiry
of stale referrals and IP-hash purge.
Call-based qualification runs in the billing worker as before.

## Environment

| Variable | Example | Notes |
| --- | --- | --- |
| `REFERRAL_LINK_BASE_URL` | `https://emotalker.com/go/ref/` | A trailing `/` makes path-style links |
| `REFERRAL_WORKER_SECRET` | 32+ random characters | Same value as the Worker secret; empty disables click tracking |
| `REFERRAL_RATE_LIMIT_MAX_REQUESTS` / `_WINDOW_SECONDS` | 20 / 600 | |
| `REFERRAL_REFERRER_COINS`, `REFERRAL_REFERRED_COINS`, `REFERRAL_MIN_CALL_SECONDS`, `REFERRAL_CLAIM_WINDOW_HOURS` | | Seed values only |

## Deploy (Coolify)

1. Add `REFERRAL_LINK_BASE_URL=https://emotalker.com/go/ref/` and
   `REFERRAL_WORKER_SECRET=<openssl rand -hex 32>` to the API, billing worker
   and offer worker services.
2. Deploy. The container runs `alembic upgrade head` (or run it once), which
   applies `20261221_0004`.
3. Make sure the offer worker and billing worker services are running.
4. Deploy the Worker (`cloudflare/referral-link-worker/README.md`).
5. Check: `curl -sI -A "Android" https://emotalker.com/go/ref/<your code>`
   returns a 302 to `play.google.com` with `referrer=`, and `/app` still works.

## Known limits

* iOS has no install referrer: iOS users must type the code within the claim window.
* Already-installed apps: the link opens the Play Store page, not the app.
  Opening the app directly needs Android App Links (`assetlinks.json` on
  emotalker.com and an intent filter). That is not set up.
* The Play install referrer is only available for Play Store installs, and only
  for about 90 days after the click.
* No FCM push for rewards (see Notifications).
