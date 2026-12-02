# Call History API

Call history is available to each participant separately. Both endpoints require a Bearer access token and accept `page` (default `1`) and `limit` (default `20`, maximum `100`). Results are ordered newest first. Only terminal calls are listed. The `calls` session remains authoritative; a database trigger maintains the indexed `call_history` snapshot when calls reach a terminal status.

## User outgoing history

`GET /api/v1/calls/history/sent` returns calls initiated by the authenticated user, including the host profile's ID, display name, and profile picture.

## Host incoming history

`GET /api/v1/calls/history/received` returns calls received by the authenticated user's host profile. The profile must exist; an inactive profile can still read its past calls. Caller details contain the caller's user ID, name, and profile picture.

## Status and duration

The response `call_status` values are `completed`, `missed`, `rejected`, `cancelled`, or `failed`. A failed call with the stored `no_answer` reason is represented as `missed`. Duration is copied from the trusted call session duration; calls without a connection are recorded with zero seconds.

## Response shape

Both endpoints return `success`, `data`, and `pagination` (`page`, `limit`, and `total`). Each data item includes `call_id`, the other participant (`host` or `caller`), `call_type`, `call_status`, `started_at`, `ended_at`, and `duration_seconds`.
