# CORS

Browsers only let a web page on another origin call this API when the API
allows that origin. The mobile apps send no `Origin` header and are not
affected by CORS.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `CORS_ALLOWED_ORIGINS` | `https://admin.emotalker.com` plus the local dev origins `http://localhost:5500`, `http://127.0.0.1:5500`, `http://localhost:5501`, `http://127.0.0.1:5501`, `http://localhost:3000` | Comma-separated origins allowed on every API path, with credentials. |
| `ACCOUNT_DELETION_ALLOWED_ORIGINS` | `https://emotalker.com,https://www.emotalker.com` | Origins allowed only on `/api/v1/account-deletion` (see `account-deletion-api.md`). |

Rules for `CORS_ALLOWED_ORIGINS`, checked at startup (the app refuses to start
otherwise):

- Exact origins only: `scheme://host[:port]`. `https://admin.emotalker.com` and
  `http://admin.emotalker.com` are different origins.
- No `*` or wildcard subdomains: credentials are allowed, so a wildcard is never safe.
- No path, query or fragment. A trailing `/` is tolerated and removed.

Setting the variable replaces the default list. In production, list only the
origins that are actually deployed, e.g.
`CORS_ALLOWED_ORIGINS=https://admin.emotalker.com`.

Allowed methods: `GET, POST, PUT, PATCH, DELETE, OPTIONS`.
Allowed request headers: `Authorization`, `Content-Type`, `Accept-Language`
(plus the CORS-safelisted headers). Preflights are cached by the browser for
10 minutes.

## Troubleshooting

Starlette's CORS middleware answers a preflight (`OPTIONS` with
`Access-Control-Request-Method`) with **400** and a plain-text reason when
something is not allowed:

- `Disallowed CORS origin`: add the exact origin to `CORS_ALLOWED_ORIGINS` and redeploy.
- `Disallowed CORS method`: the method is not in the allowed list.
- `Disallowed CORS headers`: the page sends a request header that is not allowed.

CORS only controls what browsers may read. Authentication still applies to
every request: an allowed origin gets no access without a valid token.

## Verifying in production

```bash
# Preflight from the admin panel: expect 200, access-control-allow-origin: https://admin.emotalker.com
curl -i -X OPTIONS 'https://api.emotalker.com/api/v1/admin/auth/login' \
  -H 'Origin: https://admin.emotalker.com' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: content-type,authorization'

# Login (placeholder credentials): expect 401 with access-control-allow-origin set;
# real credentials return 200 with access_token and refresh_token.
curl -i -X POST 'https://api.emotalker.com/api/v1/admin/auth/login' \
  -H 'Origin: https://admin.emotalker.com' \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@example.com","password":"<password>"}'

# Unapproved origin: expect 400 "Disallowed CORS origin" and no access-control-allow-origin
curl -i -X OPTIONS 'https://api.emotalker.com/api/v1/admin/auth/login' \
  -H 'Origin: https://evil.example' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: content-type'
```
