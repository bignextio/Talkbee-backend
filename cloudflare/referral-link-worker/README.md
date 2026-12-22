# Referral link Worker

Serves `https://emotalker.com/go/ref/<CODE>` and nothing else.

* Android: 302 to Google Play with
  `referrer=utm_source=referral&utm_medium=app_invite&referral_code=<CODE>`.
* Other devices: 302 to `FALLBACK_URL` (default `https://emotalker.com/`).
* Malformed codes: Play Store with no referrer (the app installs unattributed).
* Each GET with a well-formed code sends a click to
  `POST {API_BASE_URL}/api/v1/referrals/link-opened` in the background. The
  API ignores unknown codes. Tracking failures never affect the redirect.

The Worker only checks the code's format. The API validates it at signup.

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
