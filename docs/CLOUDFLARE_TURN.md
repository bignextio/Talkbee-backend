# Cloudflare TURN credentials

`GET /api/v1/turn/credentials` gives a signed-in app user fresh, short-lived
Cloudflare Realtime TURN credentials (an `iceServers` array) for WebRTC.

The TURN key's ID and API token stay on the server. The temporary username
and password go only to the user who asked for them. They are never stored
and never logged.

This feature does not change LiveKit, its webhooks, call signaling or
wallet logic. No database migration is needed.

## 1. Get a TURN key

1. Open the Cloudflare dashboard, then **Realtime → TURN Server**, and create a TURN key.
2. Copy the key's ID (its UID) to `CLOUDFLARE_TURN_KEY_ID`.
3. Copy the key's API token to `CLOUDFLARE_TURN_KEY_API_TOKEN`. Cloudflare shows it only once, when the key is created.

You can also create the key through the API, with an account token that has *Realtime Admin* (or *Calls Write*):

```bash
curl -X POST "https://api.cloudflare.com/client/v4/accounts/$ACCOUNT_ID/calls/turn_keys" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"name": "emotalker-production"}'
```

The response's `uid` is the key ID and `key` is the API token.

Do **not** use a Realtime (Calls) *Connection API* App ID or App Secret. Those are for SFU sessions, not TURN.

Use separate keys for staging and production, so one can be revoked without affecting the other.

## 2. Configure

| Variable | Required | Default | Notes |
|---|---|---|---|
| `CLOUDFLARE_TURN_ENABLED` | yes | `false` | When false the endpoint returns 503. |
| `CLOUDFLARE_TURN_KEY_ID` | yes | – | TURN key ID. Letters, digits, `-` and `_` only. |
| `CLOUDFLARE_TURN_KEY_API_TOKEN` | yes | – | Secret. Set it in Coolify only. |
| `CLOUDFLARE_TURN_TTL` | no | `86400` | Seconds, from 60 to 172800 (Cloudflare's 48-hour maximum). Any other value stops startup with a validation error. |
| `CLOUDFLARE_TURN_TIMEOUT_SECONDS` | no | `10` | Cloudflare response timeout. Connecting has its own timeout of at most 5 s. |
| `CLOUDFLARE_TURN_RATE_LIMIT_MAX_REQUESTS` | no | `30` | Requests allowed per user in each window. |
| `CLOUDFLARE_TURN_RATE_LIMIT_WINDOW_SECONDS` | no | `600` | Length of the rate-limit window, in seconds. |

If TURN is enabled but the key ID or token is missing, the API still starts. It logs an error at startup and on each request, and the endpoint returns 503.

## 3. API

```
GET /api/v1/turn/credentials
Authorization: Bearer <EmoTalker access token>
```

Every call asks Cloudflare for new credentials. One request is made, with no retries. The response carries `Cache-Control: no-store`.

Successful response (200):

```json
{
  "success": true,
  "data": {
    "iceServers": [
      {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:443"]},
      {
        "urls": [
          "turn:turn.cloudflare.com:3478?transport=udp",
          "turn:turn.cloudflare.com:3478?transport=tcp",
          "turns:turn.cloudflare.com:5349?transport=tcp",
          "turn:turn.cloudflare.com:443?transport=udp",
          "turn:turn.cloudflare.com:80?transport=tcp",
          "turns:turn.cloudflare.com:443?transport=tcp"
        ],
        "username": "<temporary username>",
        "credential": "<temporary password>"
      }
    ],
    "ttl": 86400
  }
}
```

The URLs are exactly the ones Cloudflare returns; none are hard-coded here. `urls` is always a list. STUN entries have no `username` or `credential`. `ttl` is the configured lifetime in seconds.

Errors use the API's usual `{"detail": "<localized message>"}` format:

| Case | Status | `detail` key |
|---|---|---|
| Missing, invalid or expired access token | 401 | auth.* |
| Account inactive or suspended | 403 | auth.* |
| Rate limit exceeded (header `Retry-After`) | 429 | `turn.rate_limited` |
| TURN disabled or not configured | 503 | `turn.unavailable` |
| Cloudflare timed out, was unreachable, or rate limited us | 503 | `turn.unavailable` |
| Cloudflare rejected the key (401/403/404) | 502 | `turn.upstream_error` |
| Cloudflare returned 5xx or a malformed body | 502 | `turn.upstream_error` |

Cloudflare's own status codes and messages are never passed on to clients.

## 4. Test it

Automated tests mock Cloudflare, so they need no credentials:

```bash
pytest tests/test_cloudflare_turn.py
```

Against a running server, with a real user's access token:

```bash
curl -s https://<api-host>/api/v1/turn/credentials \
  -H "Authorization: Bearer $ACCESS_TOKEN" | jq
```

To check the relay itself, open <https://icetest.info/> or Trickle ICE and paste the returned TURN URL, username and credential. You should see `relay` candidates.

## 5. Security

- Only authenticated, active, non-suspended users get credentials. There is no public endpoint.
- The key ID and API token are read from the environment and used only in `app/services/cloudflare_turn_service.py`. The token is a `SecretStr`, so it is hidden in settings dumps and never appears in responses or logs.
- Temporary credentials are not stored, cached or logged. Failure logs contain only Cloudflare's HTTP status.
- Each user has a Redis rate limit (`talkbee:turn:credentials:<user_id>`). If Redis is down the limiter is skipped, so calls keep working, and a warning is logged.
- Only `stun:`, `turn:` and `turns:` URLs are accepted from Cloudflare. TURN entries must carry a username and credential, otherwise the response is rejected.
- No redirects are followed, and requests go only to `https://rtc.live.cloudflare.com`.
- httpx logs request URLs at INFO, and that URL includes the key ID. The key ID is not a secret on its own (it is useless without the token). If you prefer it not in logs, set the `httpx` logger to WARNING.
- If a token leaks, create a new TURN key, deploy it, then delete the old key. Credentials already issued stay valid until their TTL ends. Cloudflare's revoke endpoint can end a single credential early.

## 6. Flutter (separate step)

Call this endpoint just before joining a call, and pass `data.iceServers` to the WebRTC configuration. With LiveKit:

```dart
final ice = (data['iceServers'] as List).map((s) => RTCIceServer(
  urls: List<String>.from(s['urls']),
  username: s['username'],
  credential: s['credential'],
)).toList();

await room.connect(url, token,
  connectOptions: ConnectOptions(
    rtcConfiguration: RTCConfiguration(iceServers: ice),
  ),
);
```

Fetch new credentials for every call. They don't need to be kept for longer than `ttl`.
