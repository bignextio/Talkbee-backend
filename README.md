# Talkbee-backend
Backend service for TalkBee

## API documentation

- [Account Deletion and Recovery API](docs/account-deletion-api.md)

Authenticated dashboard profiles, wallet and host summaries, response changes, and verification are documented in [docs/account-profile-api.md](docs/account-profile-api.md).

Run the FastAPI application and open `/docs` for the REST API reference. WebSocket connection, authentication, and event details are documented in [docs/websocket-api.md](docs/websocket-api.md).

Referral endpoints, signup attribution, configurable qualification rules, and test instructions are documented in [docs/referrals-api.md](docs/referrals-api.md).

Account deletion from the website (emailed code) and the app, with retention and purge, is documented in [docs/account-deletion-api.md](docs/account-deletion-api.md).

Post-call host ratings, public review summaries, profile integration, and verification are documented in [docs/host-ratings-api.md](docs/host-ratings-api.md).

Authenticated participants can discover their initiated, ringing, and accepted
calls using `GET /api/v1/calls/active`, including calls assigned to a host
profile that has since become inactive. This endpoint reports current backend
state; clients should refresh call details before acting on a recovered call.

## Calling deployment

Run the API with its PostgreSQL and Redis connections configured, and configure
LiveKit credentials and delivery of signed webhooks to
`/api/v1/webhooks/livekit`. Run these workers as supervised, independently
restarting processes:

- `python -m app.workers.call_timeout_worker` for ringing-call timeouts.
- `python -m app.workers.call_billing_worker` for billing, reconnect expiry, and reconciliation.
- `python -m app.workers.outbox_worker` for notifications and room cleanup.

Set `LIVEKIT_URL=wss://livekit.appmaker24.com` in the API and worker deployment
environment. Process environment variables override the local `.env`; update
deployment secrets or service definitions as applicable, and restart all
processes after changing them. The participant-token API returns this configured
URL to both callers and hosts. Keep the public TLS reverse proxy configured for
WebSocket upgrades to LiveKit and verify an authenticated room join; an
unauthenticated HTTP response alone does not confirm the upgrade or media flow.

The billing worker scans eligible calls in pages; each scan includes calls
created up to its start time. Calls becoming eligible after their position
was scanned are picked up on a subsequent cycle.

Apply Alembic revision `20261127_0002` before starting the new code. A trusted
participant departure starts a 30-second deadline; billing remains continuous.
Each participant has a separate deadline and the earliest expiry ends the call.
The billing worker persists the end at the deadline, and the outbox worker
retries presence release, room deletion and notifications. Billing reconciles
through that end time using the existing interval ledger. Outbox delivery and
external cleanup are retryable, not exactly-once network operations.

Room and participant SIDs and their SDK creation/join timestamps distinguish
sessions. Older sessions cannot overwrite newer sessions. A room-finished event
with the same second as a current join is ambiguous because webhook timestamps
have only second precision; it is ignored to avoid ending a newer session.
Events missing the necessary identifiers or timestamps are ignored and logged.
An identifiable leave received before its join is retained as a disconnected
session; a later join for that same session cannot clear the deadline. Monitor
warnings. A newer room
SID is accepted only with a strictly newer room creation timestamp. Existing
in-flight calls need an identifiable lifecycle webhook to establish session
state after migration. Grace expiry is observed on the next billing-worker scan
or a relevant webhook, token request, or end request.

LiveKit webhook delivery is not guaranteed. A lost or ambiguous leave/finish
can leave a call active and billing; a delayed leave can arrive after intervals
were already billed, and a rejoin delivered after the deadline cannot revive a
call. These cases require operational monitoring and are not solved by this
webhook-only mechanism. Keep worker clocks synchronized, supervise all three
workers, and monitor worker failures, pending outbox work, webhook delivery,
and billing reconciliation.

After restart, a participant can use `GET /api/v1/calls/active`, check call
details and request a token from `POST /api/v1/calls/{id}/token` while the call
is accepted. Clients must observe backend status and stop when it becomes
terminal; Flutter's full LiveKit recovery flow still needs implementation.

## Account deletion deployment

Account deletion supports a 30-day recovery period followed by automatic soft deletion.

Run the following workers as supervised processes:

    python -m app.workers.account_deletion_worker
    python -m app.workers.account_deletion_email_worker

New requests require a registered-email OTP and a single-use authorization.
The OTP endpoint requires Resend and returns 503 while delivery is disabled.
Keep these settings until delivery is explicitly approved.

    EMAIL_PROVIDER=smtp
    SMTP_ENABLED=false
    RESEND_ENABLED=false
    ACCOUNT_DELETION_EMAIL_ENABLED=false
    ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED=false

Dedicated Swagger documentation: /docs/account-deletion

See the [Account Deletion and Recovery API documentation](docs/account-deletion-api.md) for API contracts, migrations, testing and deployment instructions.
