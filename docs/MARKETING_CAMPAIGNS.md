# Marketing referral campaigns

Super admins run campaigns such as QR codes on tea cups, influencers, social
posts, colleges, affiliates and offline flyers. Each campaign has its own
code, links, print batches, rewards, qualification rule, limits, expenses and
analytics. Campaigns sit beside friends' referrals (the organic program in
`REFERRAL_PROGRAM.md`) and never change how organic referrals work.

## How it works

1. An admin creates a campaign (draft). It gets a code: custom, or generated
   from the slug (e.g. `TEACUPCHEN7K3Q`). Campaign codes are 3-40 letters,
   digits, `-` or `_`, and are never shaped like a user's code (ten hex
   characters), so the two can never collide. A code is never reused, even
   after it is retired.
2. The share link is `REFERRAL_LINK_BASE_URL + code`, with the campaign's UTM
   tags. Each print batch has its own link with `utm_content=<batch>`. The
   admin panel encodes these links in QR codes.
3. The Cloudflare Worker sends Android visitors to Google Play, with the code
   and UTM tags in the install referrer, and records a click.
4. On first launch the app sends `POST /api/v1/referrals/first-open` once per
   install (keyed by a random install id, stored only as a keyed hash).
5. At sign-in the app sends `install_referral_code`, `install_id` and the UTM
   tags. If the campaign is active, inside its dates and under its limits,
   the new account gets a campaign referral with a **rules snapshot**: the
   reward amounts, recipient and qualification rule in force at that moment.
6. When the referral qualifies under its snapshot (registration, first
   purchase, paid call, or paid call using purchased coins), coins are
   credited through the wallet ledger exactly once: the reward account gets
   the referrer reward and the new user gets the friend reward. Held
   referrals wait for approval in Referral Management.

Editing a campaign changes only referrals accepted afterwards. A referral
always pays what its snapshot says.

## Who gets the referrer reward

| `reward_recipient_mode` | Referrer reward goes to |
| --- | --- |
| `designated_account` | A company or partner account (`beneficiary_user_id`) |
| `beneficiary_account` | e.g. an influencer's own app account (`beneficiary_user_id`) |
| `none` | Nobody. Only the new user can be rewarded |

The reward account must be active, and older than
`minimum_beneficiary_account_age_days`, when the campaign is activated. If it
is closed later, new referrals are held for review (`beneficiary_ineligible`).
A user can never be referred by their own campaign account.

A campaign with no rewards at all is **tracking only**: sign-ups are counted
(`outcome = tracked`) but no referral is created, so the user can still use a
friend's code.

## Lifecycle

`draft → active ⇄ paused → completed → archived`. `activate` also works from
`completed`. Archived campaigns are read-only. Pausing, completing or
archiving stops new referrals only: accepted ones can still qualify within
their window. The code can change only in `draft` or `paused`.

## Limits and fraud checks

* `max_lifetime_referrals`, `max_daily_referrals` (campaign timezone): over
  the limit, a sign-up is counted (`outcome = limit_reached`) but not referred.
* Always on, whatever the campaign says: one referral per account and per
  Google identity, none after a paid call, the claim window, and the
  platform IP velocity flag (`ip_velocity`).
* With `fraud_checks_enabled`: `max_network_signups_per_day` per network
  (`network_limit`) and `manual_review_threshold_per_day` (`review_threshold`).
* `hold_all_for_review` holds every referral (`manual_review`).

Limits are enforced under a row lock on the campaign, so concurrent sign-ups
cannot exceed them.

## Sign-up bonus

A campaign can also pay promotional coins to every new user it brings, using
the registration bonus engine (`REGISTRATION_BONUS.md`). The bonus pays only
while `signup_bonus_enabled` is on and the campaign is `active`. Bonuses that
used to be configured per `campaign_code` were moved into campaigns by
migration `20261224_0001`; their codes keep working. `POST
/api/v1/admin/marketing/bonus-config` now answers 409 and campaign bonuses are
edited with their campaign. The global default bonus is unchanged.

## Attribution

Sign-in tries, in order: a typed friend's code (`referral_code`), the install
referrer code (`install_referral_code`), then the legacy path: a
`campaign_code` (utm_campaign) that is itself a campaign code (old `TEA2027`
posters), or that is the `utm_campaign` of exactly one campaign (app builds
that ignore codes that are not ten characters). Each new user belongs to at
most one campaign (`marketing_attributions`, one row per user, with source,
outcome, batch and UTM tags).

## Analytics

`GET /api/v1/admin/marketing/campaigns/{id}/analytics` returns:

* **Observed**: link clicks and first opens (counted when they happened),
  then a cohort of users who registered in the period, with all their
  activity to date: registrations, purchases and revenue, paid calls,
  referral statuses, coins credited (referrer, friend, sign-up bonus) and
  expenses.
* **Estimated**: unique clicks (per visitor per day, from the Worker's
  visitor key), attributable host payouts, net contribution (revenue minus
  host payouts minus expenses; coins are not valued in rupees) and ROI.
* A funnel, a daily series in the campaign timezone, an optional breakdown
  by batch, `utm_source`, `utm_medium` or `utm_content`, and definitions.

Clicks are never installs. First opens are reported by the device.

## Endpoints

App and Worker (`/api/v1/referrals`):

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/link-opened` | Worker only (`X-Referral-Worker-Secret`). Now also takes `utm_*` and `visitor_key` |
| POST | `/first-open` | No token; rate limited per IP. `referral_code`, `install_id`, `utm_*` |

`POST /api/v1/auth/google` also takes `install_id`, `install_utm_source`,
`install_utm_medium` and `install_utm_content`.

Admin (`/api/v1/admin/marketing/campaigns`; `marketing.read` to view,
`marketing.manage` to change; every change is audited):

| Method | Path | Notes |
| --- | --- | --- |
| GET | `` | List with headline numbers |
| POST | `` | Create (draft) |
| GET | `/code-availability?code=` | Is a code free |
| GET / PATCH | `/{id}` | Read / edit |
| POST | `/{id}/activate`, `/pause`, `/complete`, `/archive` | Lifecycle |
| POST | `/{id}/code` | Change the code (draft or paused) |
| POST / PATCH | `/{id}/batches`, `/{id}/batches/{batch_id}` | Print batches |
| POST | `/{id}/expenses`, `/{id}/expenses/{expense_id}/void` | Expenses (rupees) |
| GET | `/{id}/analytics` | See above |
| GET | `/{id}/events` | Tracking events |
| GET | `/{id}/referrals` | Also needs `referrals.read` (names and emails) |
| GET | `/{id}/export.csv` | Audited; user IDs only |

`/api/v1/admin/referrals` gains `kind` (`organic` or `campaign`) and
`campaign_id` filters, and each item says which campaign and snapshot it has.
Top referrers in the overview count friends' referrals only.

## Background jobs

The offer worker also runs `qualify_campaign_registrations` for campaigns
that qualify on registration, so crediting never slows down sign-in.

## Deploy

1. Deploy the API. Migration `20261224_0001` creates the campaign tables and
   moves code-specific bonuses into campaigns. No new environment variables.
2. Then deploy the Worker. Older API versions refuse its new fields.
3. Then release the app update that sends first opens and install UTM tags.
   Older app builds keep working; their campaign sign-ups are attributed by
   `utm_campaign` when it identifies one campaign.
