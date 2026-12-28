# Referral link Worker

Serves `https://emotalker.com/go/ref/<CODE>` and nothing else. `<CODE>` is a
friend's ten-character code or a marketing campaign code (3-40 letters, digits,
`-` or `_`).

* Android: 302 to Google Play with
  `referrer=utm_source=referral&utm_medium=app_invite&referral_code=<CODE>`.
  Campaign links carry their UTM tags, which replace the defaults and add
  `utm_campaign` and `utm_content` (the print batch), e.g.
  `/go/ref/TEACUP7K3Q?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup&utm_content=batch-1`.
  Malformed tags are dropped.
* Other devices: 302 to `FALLBACK_URL` (default `https://emotalker.com/`).
* Malformed codes: Play Store with no referrer (the app installs unattributed).
* Each GET with a well-formed code sends a click to
  `POST {API_BASE_URL}/api/v1/referrals/link-opened` in the background, with
  the UTM tags and a visitor key: a SHA-256 of the client address, browser and
  UTC day, used to estimate unique clicks. The raw address is never sent. The
  API ignores unknown codes. Tracking failures never affect the redirect.
* Each click also carries where it came from and roughly where the visitor
  was:
  * `click_source`: the in-app browser (Instagram, Facebook, WhatsApp, …),
    else the Android app that opened the browser (`android-app://` referrer),
    else the referring website (`referrer_host`: host only, never the path or
    query), else `direct` (QR scans, typed links, apps that hide it).
  * `device`: android, ios, desktop or other, from the User-Agent.
  * `country`, `region`, `city`: Cloudflare's `request.cf` geolocation of the
    visitor's network. Approximate; coordinates and postal code are not sent.

The Worker only checks the code's format. The API validates it at signup.

**Deploy order:** deploy the API first. Older API versions refuse new click
fields (UTM, `visitor_key`, and now source, device and location), so clicks
would stop being counted until the API is updated (redirects keep working
either way).

## Test

```sh
npm test        # node --test, no dependencies
```

## Deploy with Docker (no login prompt)

```sh
cd cloudflare/referral-link-worker
cp deploy.env.example deploy.env    # fill in the three values
docker compose run --rm --build deploy
```

It runs the tests, deploys, and sets `REFERRAL_WORKER_SECRET`, then exits.
Run it again after any change to the Worker. `deploy.env` is never
committed or copied into the image.

The API token needs the "Edit Cloudflare Workers" template, limited to your
account and the `emotalker.com` zone.

## Deploy by hand

```sh
cd cloudflare/referral-link-worker
npx wrangler login
npx wrangler secret put REFERRAL_WORKER_SECRET   # same value as the API
npx wrangler deploy
```

The route `emotalker.com/go/ref/*` is more specific than any existing `/go/*`
or `/app` route, so those keep working. After deploying, check both:

```sh
curl -sI -A "Mozilla/5.0 (Linux; Android 14)" https://emotalker.com/go/ref/A1B2C3D4E5
curl -sI https://emotalker.com/app
```
