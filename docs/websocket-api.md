# TalkBee WebSocket API

The backend currently exposes one WebSocket endpoint. It is for host presence and incoming host events. There is no caller/customer WebSocket endpoint.

## Host presence and call events

**Path:** `/api/v1/ws/host`  
**Client:** An authenticated, active host account. Multiple devices may connect for the same host.

### Authentication and connection

1. Call `POST /api/v1/hosts/me/presence/ws-ticket` with `Authorization: Bearer <access_token>`.
2. Open `wss://<api-host>/api/v1/ws/host?ticket=<single-use-ticket>` before the ticket expires. The API returns the configured ticket lifetime and WebSocket path.
3. The ticket is consumed on connection and is bound to the TalkBee account. Reuse, expiration, an invalid ticket, an inactive account, or a missing/inactive host profile is rejected. JWTs must not be put in the WebSocket URL.
4. Keep the connection alive by sending heartbeats. Each device has an independent connection; disconnecting one device does not remove another device's presence.

### Client-to-server messages

Messages are JSON and reject unknown fields.

```json
{"event":"heartbeat"}
```

```json
{"event":"set_availability","data":{"accepting_calls":true}}
```

```json
{"event":"set_away"}
```

`accepting_calls` is a strict boolean. Availability can only be enabled while the host has a live connection; busy-state conflicts are reported as an error event. The host's database `is_active` profile flag and Redis `accepting_calls` preference represent different states.

### Server-to-client messages

After a successful connection, the server sends:

```json
{"event":"presence_connected","data":{"status":"online","accepting_calls":false,"current_call_id":null}}
```

Presence changes are broadcast as `presence_updated`, with the same data fields. A heartbeat is acknowledged as:

```json
{"event":"heartbeat_ack","data":{"status":"online"}}
```

The existing call outbox and timeout worker can publish these host-scoped call events. `incoming_call` includes a `data` object with `call_id`, `caller_id`, nullable `caller_name`, nullable `caller_profile_image`, `call_type`, `coins_per_minute`, `status`, `created_at`, and `expires_at`. Example:

```json
{"event":"incoming_call","data":{"call_id":"22222222-2222-4222-8222-222222222222","caller_id":"33333333-3333-4333-8333-333333333333","caller_name":"Jordan","caller_profile_image":null,"call_type":"audio","coins_per_minute":10,"status":"ringing","created_at":"2026-11-18T10:30:00Z","expires_at":"2026-11-18T10:30:30Z","event_id":"44444444-4444-4444-8444-444444444444"}}
```

Host-scoped `call_cancelled` and `call_timeout` events carry a call ID, resulting status, and (for timeout) reason. Event IDs on outbox deliveries can be used to deduplicate redelivery. After reconnecting, call `GET /api/v1/hosts/me/calls/incoming` to recover calls that remain unexpired and ringing.

The presence event transport also accepts `call_ended`, but the current API has no call termination flow that emits it. Caller-targeted `call_accepted`, `call_rejected`, and `call_timeout` messages are published to a Redis user channel; there is no caller WebSocket route in this backend to deliver them to a connected customer.

### Errors and reconnects

In-band errors use an `error` event. Current codes include `invalid_message`, `host_inactive`, `availability_conflict`, and `presence_unavailable`. Payloads may include a safe explanatory message for availability conflicts.

Authentication/connection failures close with:

- `4401`: invalid, expired, or already consumed ticket.
- `4403`: active host account required.
- `1001`: heartbeat timed out or connection expired; obtain a fresh ticket and reconnect.
- `1008`: repeated invalid messages or message rate limit exceeded.
- `1009`: message too large.
- `1011`: presence storage or connection failure.

The server currently allows messages up to 4096 bytes, limits clients to 30 messages per minute, and closes after three invalid messages. Obtain a new single-use ticket for every reconnect. On connection close, that device's presence registration is removed; Redis presence handles other active devices independently.

### Worker processes

Run the durable call notification publisher separately with `python -m app.workers.outbox_worker` and call timeout processor with `python -m app.workers.call_timeout_worker`. WebSocket delivery uses Redis Pub/Sub, so delivery is not an acknowledgement from the host device; the incoming-call recovery endpoint is the reconnect path.
