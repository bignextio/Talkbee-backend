# First-registration bonus coins

New users receive promotional coins when they register. Marketing campaigns
(for example the TEA2027 tea-glass QR code) can override the global amount.
Everything is configured from the admin dashboard; no deploy is needed.

## Flow

1. The QR code opens the Play Store with an install referrer:
   `https://play.google.com/store/apps/details?id=<package>&referrer=utm_source%3Dqr%26utm_campaign%3DTEA2027`
2. On first launch the app reads the referrer (Play Install Referrer API) and
   sends `campaign_code` (and `app_version`) with `POST /api/v1/auth/google`.
   iOS has no install referrer: those users get the global default.
3. When that sign-in creates the account, the backend stores the attribution
   (`user_signup_attributions`, `bonus_status = pending`) in the same
   transaction as the user. A failed registration therefore never leaves a bonus.
4. After the registration commits, the bonus is processed in its own transaction:
   * the account must be active, not suspended, not pending deletion;
   * no earlier registration bonus for this user or this Google account
     (also after an admin anonymised a previous account);
   * an enabled campaign matching the code, whose window contains the
     registration time, whose minimum app version is met and whose recipient
     and coin limits have room, otherwise the global default under the same rules;
   * the coins are credited through the wallet service as a
     `registration_bonus` ledger entry, with a `bonus_grants` row and the
     campaign counters, all in one transaction.
5. The sign-in response carries `registration_bonus` when this request
   credited it (otherwise `null`); the app shows the welcome dialog from it.
6. If processing fails (database error), nothing is credited and the row stays
   `pending`; the offer worker retries it every tick for 7 days. Existing users
   signing in never trigger bonus processing. Malformed or unknown campaign
   codes never fail a sign-in.

Duplicate protection does not depend on the app: the attribution row lock
serializes concurrent requests for one user, the campaign row lock
serializes limit checks, and unique constraints on `bonus_grants`
(`user_id, bonus_type`), (`identity_hash, bonus_type`) and on the ledger
idempotency key `registration_bonus:<user_id>` back them up.
`identity_hash` is a SHA-256 of the Google account ID, kept after admin
anonymisation so the same Google account cannot claim twice.

## Promotional coins in the wallet

* `wallets.balance_coins` stays the total spendable balance, so call start
  checks, admin views and offers are unchanged. `wallets.promo_balance_coins`
  is the promotional part (a check constraint keeps it within the total, and
  the ledger trigger now also guards it).
* Call billing spends promotional coins first, soonest-expiring lot first.
  Each `debit` ledger row records `promo_coins`. Hosts earn normally on
  minutes paid with promotional coins: the platform funds the bonus.
* Unspent bonus coins expire `validity_days` after crediting. Expiry writes
  one `promo_expiry` ledger row per lot. It runs before every debit and call
  start, when the user opens their wallet, and in the offer worker for everyone else.
* Bonus coins are never mixed with purchases: purchases stay `purchase`
  rows, bonuses are `registration_bonus` rows, and `promo_coins` shows how
  much of each debit was promotional. No payment gateway is involved.

## Configuration (admin)

The migration creates a disabled global default (100 coins, 30 days).
`{coins}` in `notification_message` is replaced by the amount.

| Field | Meaning |
| --- | --- |
| `campaign_code` | Campaign code (uppercase), `null` for the global default; cannot change after creation |
| `enabled` | Enable or disable this bonus |
| `bonus_coins` | Coins per new user (1 to 100000) |
| `validity_days` | Days before unspent coins expire |
| `starts_at`, `ends_at` | Registration window (optional, with timezone) |
| `max_recipients`, `max_total_coins` | Limits (optional) |
| `min_app_version` | Minimum app version (optional) |
| `description` | Wallet ledger description |
| `notification_message` | Message shown to the user |

Changes apply to bonuses credited afterwards; credited bonuses keep their
amount and expiry. Every change is written to the admin audit log.

Permissions: `marketing.read` (super admin, finance) and `marketing.manage`
(super admin).

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/auth/google` | Optional `campaign_code`, `app_version`; response `registration_bonus` |
| GET | `/api/v1/admin/marketing/bonus-config` | Default and campaigns with status and remaining allocation |
| POST | `/api/v1/admin/marketing/bonus-config` | Retired: always 409. Campaign bonuses belong to marketing campaigns |
| PATCH | `/api/v1/admin/marketing/bonus-config/{id}` | Change the default; 409 for a bonus that belongs to a marketing campaign |
| GET | `/api/v1/admin/marketing/bonus-analytics` | Totals, per campaign, per UTC day |
| GET | `/api/v1/admin/marketing/campaigns/{id}/bonus-analytics` | One configuration |
| GET | `/api/v1/wallet` | Adds `promo_balance_coins`, `purchased_balance_coins`, `promo_expires_at` |
| GET | `/api/v1/wallet/transactions` | Adds `promo_coins`; types `registration_bonus`, `promo_expiry` |
| GET | `/api/v1/wallet/bonus-history` | The user's bonuses |

## Analytics

All figures are aggregated from `bonus_grants` and `coin_purchases`, filtered
by the time the bonus was credited (`date_from`, `date_to`):

* bonuses, coins credited, recipients;
* coins spent, expired (including overdue lots not yet swept) and outstanding;
* paying users: recipients with a `paid` coin purchase after their bonus,
  and the revenue of those purchases;
* per campaign, with remaining recipients and coins under the limits;
* credits per UTC day (last 30 days by default, at most 366).

## Operations

* Migration `20261221_0003` adds the tables and columns, and seeds the
  disabled global default. It adds no new environment variables.
* To start a campaign: create a marketing campaign with a sign-up bonus
  (`MARKETING_CAMPAIGNS.md`) and print its link. Migration `20261224_0001`
  moved existing code-specific bonuses into marketing campaigns; their
  `utm_campaign` codes keep working.
* To stop all bonuses at once: disable the default and every campaign.
* Fraud: bonus coins spent on calls become real host earnings. Keep
  `max_recipients` and `max_total_coins` on every campaign, and watch
  campaigns whose spend is high but whose paying users are few.
