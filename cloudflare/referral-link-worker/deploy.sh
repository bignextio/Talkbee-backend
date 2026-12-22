#!/bin/sh
# Tests, deploys and sets the shared secret without any prompt.
set -eu

missing=""
for name in CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID REFERRAL_WORKER_SECRET; do
  eval "value=\${$name:-}"
  [ -n "$value" ] || missing="$missing $name"
done
if [ -n "$missing" ]; then
  echo "Missing:$missing (see deploy.env.example)" >&2
  exit 1
fi

echo "Running the Worker tests..."
npm test --silent

echo "Deploying the Worker..."
wrangler deploy

# After the deploy, because the Worker must exist to hold a secret. Sent on
# stdin so it never appears in the process list or the logs.
echo "Setting REFERRAL_WORKER_SECRET..."
printf '%s' "$REFERRAL_WORKER_SECRET" | wrangler secret put REFERRAL_WORKER_SECRET

echo "Done. Check: curl -sI -A 'Mozilla/5.0 (Linux; Android 14)' https://emotalker.com/go/ref/A1B2C3D4E5"
