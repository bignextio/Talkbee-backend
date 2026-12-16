# Personalized coin package offers

The backend creates time-limited offers for each user from their real wallet,
purchase and call history. An offer is a snapshot: a package plus bonus coins
and/or a discount, valid until `expires_at` (UTC). Package defaults are never
changed. The client never sends prices or coins; every value is read from the
stored offer on the server. Request and response examples are also in `/docs`
under **Wallet Offers** and **Admin Offers**.

## How offers are generated

Offers are generated only by the background worker (`python -m app.workers.offer_worker`),
never when the app opens. One pass runs at most every `generation_interval_minutes`,
across every installed instance, for active, non-suspended users who have had a
connected call or a paid purchase. Expiry is applied by the worker and also on every
offer request.

When several rules match, the one with the lowest priority number wins.

| Rule | Priority | When it matches | Default benefit | Validity | Cooldown |
| --- | --- | --- | --- | --- | --- |
| `low_balance` | 10 | Has paid before, and the balance covers less than 1 day of the user's average daily spend | +20% bonus on a package covering about 7 days of use | 1 h | 24 h |
| `almost_exhausted` | 20 | 70–90% of the coins from the last recharge have been used | +15% bonus on the last package bought | 6 h | 48 h |
| `frequent_caller` | 30 | 5 or more calls in 7 days, or 50 or more coins a day | +20% bonus on the next larger package (video wording if 60% or more of calls are video) | 24 h | 72 h |
| `high_value` | 40 | 3 or more purchases, and 90-day spend at least 1.5× the platform average (needs 3 or more paying users) | +25% bonus on a larger package | 24 h | 7 d |
| `win_back` | 50 | Has paid before, and no call or purchase for 3–7 days | +15% bonus on the user's most-bought package | 3 d | 7 d |
| `first_purchase` | 60 | At least 1 connected call and no purchase yet | +20% bonus on the smallest package | 24 h | 7 d |

Bonus coins are `floor(package coins × bonus %)`. They are capped first by the
rule's `max_bonus_coins` and then by the global `max_bonus_coins`. Discounts are
capped by `max_discount_percentage`, and a price never drops below `min_final_price`.

Abuse limits (all configurable): 1 open offer per user at a time, 2 generated
per rolling 24 h, and 4 converted per rolling 30 days. On top of these, each
rule has its own cooldown. Each user has a database lock while offers are
generated, and a partial unique index allows only one open offer per user and campaign.

## User API (`/api/v1/wallet/offers`)

Every endpoint needs `Authorization: Bearer <access_token>`. Titles and descriptions
follow `Accept-Language` (en, ml, hi, ta, te, kn). Another user's offer returns 404.

| Method | Path | Result |
| --- | --- | --- |
| GET | `/wallet/offers` | Open offers (active, viewed, clicked) that have not expired |
| GET | `/wallet/offers/history?page=1&limit=20&status=` | Seen or finished offers, newest first |
| GET | `/wallet/offers/{id}` | One offer |
| POST | `/wallet/offers/{id}/view` | Records the first view. Calling it again changes nothing |
| POST | `/wallet/offers/{id}/click` | Records the first click |
| POST | `/wallet/offers/{id}/dismiss` | The offer can no longer be used |
| POST | `/wallet/offers/{id}/purchase` | HTTP 201: creates or reuses a Razorpay order for the offer |

An offer looks like this:

```json
{
  "id": "…", "title": "Running low on coins?", "description": "Recharge Value Pack now and get 20% extra coins: 325 coins in total.",
  "offer_type": "bonus", "target_rule": "low_balance", "status": "active",
  "package": {"id": "…", "name": "Value Pack", "coin_amount": 250, "bonus_coins": 25},
  "currency": "INR", "original_price": 99.0, "discounted_price": null, "final_price": 99.0,
  "discount_percentage": 0.0, "bonus_percentage": 20.0, "bonus_coins": 50, "total_coins": 325,
  "generated_at": "2026-12-16T09:00:00Z", "expires_at": "2026-12-16T10:00:00Z",
  "server_time": "2026-12-16T09:10:00Z", "seconds_remaining": 3000
}
```

Clients should base the countdown on `seconds_remaining` at `server_time`, not on the device
clock. `offer_type` is `bonus`, `discount` or `bonus_discount`.

### Buying an offer

1. Call `POST /wallet/offers/{id}/purchase` with no body. The alternative,
   `POST /wallet/purchase/initiate` with `{"package_id": "…", "offer_id": "…"}`,
   gives the same result and returns 409 if the package doesn't match. The
   response is the usual purchase response plus
   `offer: {offer_id, original_price, final_price, offer_bonus_coins, total_coins, expires_at}`.
   Tapping again reuses the same pending order.
2. Open Razorpay with `razorpay_order_id`, `amount` and `razorpay_key_id`.
3. Call `POST /wallet/purchase/verify`, exactly as for a normal purchase. The response adds
   `offer_bonus_coins` and `personalized_offer_id`.

After the signature (or the webhook) is verified, one transaction:

- credits the package coins under the existing `coin-purchase:{id}` ledger key
- credits the offer bonus as a separate `credit` entry, key `coin-purchase-offer-bonus:{id}`
- marks the offer `converted`

Retries and the webhook never credit twice, and each offer can have only one paid purchase.
An order paid before the offer expired is still honoured if the payment arrives later.
Purchases without an offer work exactly as before.

| Status | Key | When |
| --- | --- | --- |
| 404 | `offers.not_found` | Unknown offer, or another user's |
| 410 | `offers.expired` | The offer has expired |
| 409 | `offers.already_converted` | The offer was already bought |
| 409 | `offers.not_available` | Dismissed or cancelled |
| 409 | `offers.package_unavailable` | The package or campaign was disabled |
| 409 | `offers.package_mismatch` | `offer_id` doesn't belong to `package_id` |
| 503 / 502 | `offers.payments_unavailable` / `offers.payment_start_failed` | Razorpay is not configured, or the order failed |

## Admin API (`/api/v1/admin/offers`)

Reads need `offers.read` (super admin, finance). Writes need `offers.manage`
(super admin) and are recorded in the admin audit log.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/analytics?date_from=&date_to=` | Generated, active, viewed, clicked, converted, expired, dismissed, CTR, conversion, bonus coins, revenue, discounts, and a breakdown per rule |
| GET / PATCH | `/settings` | Global switch, caps, discount limits, generation interval |
| GET | `/rules` | All rule settings |
| PATCH | `/rules/{rule_key}` | Priority, bonus/discount %, caps, validity, cooldown, eligible packages, thresholds (partial; unknown keys and inverted ranges are rejected), custom text templates |
| GET | `/campaigns` | Campaigns (rule × package) |
| PATCH | `/campaigns/{id}` | `{"is_active": false}` cancels the campaign's open offers |
| GET | `/user-offers?status=&target_rule=&user_id=` | Offers handed out |
| GET | `/user-offers/{id}/events` | Event history: generated, viewed, clicked, purchase_initiated, converted, dismissed, expired, cancelled |
| GET | `/users/{user_id}/preview` | Behaviour profile and matching rules; creates nothing |
| POST | `/users/{user_id}/generate` | Generates an offer now, with all caps applied |

The analytics are computed from the stored offers and paid purchases; nothing is estimated.

## Deployment

1. `alembic upgrade head` runs migration `20261216_0001`, which adds the tables, seeds
   the settings and rules, and adds offer columns to `coin_purchases`.
2. Run `python -m app.workers.offer_worker`. The Docker image already starts it
   alongside the other workers.
3. Optional settings: `OFFER_WORKER_POLL_SECONDS` (default 60) and
   `OFFER_GENERATION_BATCH_SIZE` (default 200).
