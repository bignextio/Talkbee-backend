"""Hosts stay available with the app closed and calls ring by push.

- Push messages: FCM (Android) and APNs VoIP (iPhone) through httpx.MockTransport.
- Presence: against a real local Redis (db 15), skipped when none is running.
- Event handling: fake presence and push services.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import SecretStr

from app.core.config import settings
from app.services import host_background_service as hb
from app.services.presence_service import PresenceService
from app.services.push_service import ApnsVoipSender, FcmSender, PushOutcome, PushService, PushTarget, can_ring


def run(coro):
    return asyncio.run(coro)


def target(platform, kind):
    return PushTarget(uuid4(), platform, kind, f"{kind}-{uuid4().hex}")


def call_data(seconds=25):
    return {
        "call_id": str(uuid4()),
        "caller_name": "Asha",
        "caller_profile_image": None,
        "call_type": "video",
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
    }


# ---------------------------------------------------------------- push messages


@pytest.fixture
def config(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    monkeypatch.setattr(settings, "FIREBASE_PROJECT_ID", "emotalker-test")
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", SecretStr('{"project_id": "emotalker-test"}'))
    monkeypatch.setattr(settings, "APNS_KEY_ID", "KEY123")
    monkeypatch.setattr(settings, "APNS_TEAM_ID", "NJ734KNBS8")
    monkeypatch.setattr(settings, "APNS_PRIVATE_KEY", SecretStr(pem))
    monkeypatch.setattr(settings, "APNS_BUNDLE_ID", "com.emotalker.ios")
    monkeypatch.setattr(settings, "APNS_USE_SANDBOX", True)
    return {"public_key": key.public_key()}


class Provider:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.replies: dict[str, httpx.Response] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for marker, reply in self.replies.items():
            if marker in str(request.url):
                return reply
        return httpx.Response(200, json={"name": "projects/x/messages/1"})


def push_service(provider):
    transport = httpx.MockTransport(provider.handler)
    fcm = FcmSender(settings, transport=transport)
    fcm._access_token = lambda: "google-access-token"
    return PushService(settings, fcm=fcm, apns=ApnsVoipSender(settings, transport=transport))


def test_incoming_call_rings_android_by_fcm_and_iphone_by_voip(config):
    provider = Provider()
    android, iphone_voip, iphone_fcm = target("android", "fcm"), target("ios", "voip"), target("ios", "fcm")
    data = call_data()
    outcome = run(push_service(provider).send_incoming_call([android, iphone_voip, iphone_fcm], data))

    assert outcome.sent == 2 and not outcome.dead and not outcome.failed
    fcm_request, apns_request = provider.requests
    body = json.loads(fcm_request.content)["message"]
    assert fcm_request.url.path == "/v1/projects/emotalker-test/messages:send"
    assert fcm_request.headers["authorization"] == "Bearer google-access-token"
    assert body["token"] == android.token
    assert body["android"]["priority"] == "HIGH"
    assert 1 <= int(body["android"]["ttl"].rstrip("s")) <= 25
    assert body["data"]["type"] == "incoming_call" and body["data"]["call_id"] == data["call_id"]
    assert all(isinstance(value, str) for value in body["data"].values())
    assert "notification" not in body  # data only: the app shows the call screen

    assert apns_request.url.host == "api.sandbox.push.apple.com"
    assert apns_request.url.path == f"/3/device/{iphone_voip.token}"
    assert apns_request.headers["apns-push-type"] == "voip"
    assert apns_request.headers["apns-topic"] == "com.emotalker.ios.voip"
    assert apns_request.headers["apns-priority"] == "10"
    token = apns_request.headers["authorization"].removeprefix("bearer ")
    claims = jwt.decode(token, config["public_key"], algorithms=["ES256"])
    assert claims["iss"] == "NJ734KNBS8" and jwt.get_unverified_header(token)["kid"] == "KEY123"
    assert json.loads(apns_request.content)["caller_name"] == "Asha"


def test_dead_tokens_are_reported_and_other_errors_are_not(config):
    provider = Provider()
    dead_android, failing_android, dead_iphone = target("android", "fcm"), target("android", "fcm"), target("ios", "voip")
    provider.replies = {
        dead_android.token: httpx.Response(404, json={"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}}),
        failing_android.token: httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}}),
        dead_iphone.token: httpx.Response(410, json={"reason": "Unregistered"}),
    }
    service = push_service(provider)
    # The token travels in the FCM body, not the URL: route by body.
    original = provider.handler

    def by_body(request):
        provider.requests.append(request)
        text = request.content.decode() + str(request.url)
        for marker, reply in provider.replies.items():
            if marker in text:
                return reply
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(by_body)
    service.fcm._transport = transport
    service.apns._transport = transport
    assert original  # unused default handler
    outcome = run(service.send_incoming_call([dead_android, failing_android, dead_iphone], call_data()))
    assert set(outcome.dead) == {dead_android.id, dead_iphone.id}
    assert outcome.failed == [failing_android.id]


def test_nothing_is_sent_when_push_is_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", SecretStr(""))
    monkeypatch.setattr(settings, "FIREBASE_SERVICE_ACCOUNT_FILE", "")
    monkeypatch.setattr(settings, "APNS_PRIVATE_KEY", SecretStr(""))
    provider = Provider()
    outcome = run(push_service(provider).send_incoming_call([target("android", "fcm"), target("ios", "voip")], call_data()))
    assert outcome.sent == 0 and provider.requests == []


def test_call_ended_goes_to_android_only_and_notices_to_fcm(config):
    provider = Provider()
    service = push_service(provider)
    android, iphone_voip, iphone_fcm = target("android", "fcm"), target("ios", "voip"), target("ios", "fcm")
    run(service.send_call_ended([android, iphone_voip, iphone_fcm], "call-1"))
    assert len(provider.requests) == 1
    assert json.loads(provider.requests[0].content)["message"]["data"] == {"type": "call_ended", "call_id": "call-1"}

    provider.requests.clear()
    run(service.send_notice([android, iphone_voip, iphone_fcm], title="T", body="B", kind="calls_turned_off"))
    tokens = {json.loads(r.content)["message"]["token"] for r in provider.requests}
    assert tokens == {android.token, iphone_fcm.token}


def test_can_ring():
    assert can_ring([target("android", "fcm")])
    assert can_ring([target("ios", "voip")])
    assert not can_ring([target("ios", "fcm")])  # notices only
    assert not can_ring([])


# ---------------------------------------------------------------- presence in Redis


@pytest.fixture
def redis_presence(monkeypatch):
    from redis.asyncio import Redis

    url = os.getenv("PRESENCE_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")

    async def ping():
        client = Redis.from_url(url, decode_responses=True)
        try:
            await client.ping()
        finally:
            await client.aclose()

    try:
        run(ping())
    except Exception:
        pytest.skip("No local Redis for presence tests")
    return url


def with_presence(url, scenario):
    from redis.asyncio import Redis

    async def go():
        client = Redis.from_url(url, decode_responses=True)
        try:
            return await scenario(PresenceService(client, ttl_seconds=75))
        finally:
            await client.aclose()

    return run(go())


def test_accepting_host_stays_available_with_the_app_closed(redis_presence):
    host_id, user_id = uuid4(), uuid4()

    async def scenario(presence):
        await presence.register_connection(host_id, user_id, f"ws-{uuid4().hex}")
        await presence.set_host_availability(host_id, True, user_id=user_id)
        await presence.register_push_presence(host_id, user_id)
        assert await presence.live_connection_count(host_id) == 1

        # The app closes: its WebSocket goes away, the push connection stays.
        members = await presence.redis.smembers(presence._keys(host_id)[1])
        socket_id = next(m for m in members if not m.startswith("push-"))
        await presence.unregister_connection(host_id, socket_id)
        assert await presence.live_connection_count(host_id) == 0
        assert (await presence.get_host_presence(host_id))["status"] == "available"
        assert host_id in await presence.get_available_host_ids([host_id])
        ttl = await presence.redis.ttl(f"talkbee:presence:connection:push-{host_id}")
        assert ttl > 24 * 3600

        # Turning calls off drops the push connection: offline.
        await presence.set_host_availability(host_id, False, user_id=user_id)
        await presence.unregister_push_presence(host_id)
        assert (await presence.get_host_presence(host_id))["status"] == "offline"

    with_presence(redis_presence, scenario)


def test_reservation_works_for_a_push_only_host(redis_presence):
    host_id, user_id, call_id = uuid4(), uuid4(), uuid4()

    async def scenario(presence):
        await presence.register_push_presence(host_id, user_id)
        await presence.set_host_availability(host_id, True, user_id=user_id)
        result = await presence._operate("reserve", host_id, call_id=call_id)
        assert result["code"] == 1 and result["status"] == "busy"
        await presence._operate("release_reservation", host_id, call_id=call_id)
        await presence.unregister_push_presence(host_id)

    with_presence(redis_presence, scenario)


def test_missed_call_streak(redis_presence):
    host_id = uuid4()

    async def scenario(presence):
        assert await presence.record_missed_call(host_id) == 1
        assert await presence.record_missed_call(host_id) == 2
        await presence.reset_missed_calls(host_id)
        assert await presence.record_missed_call(host_id) == 1
        await presence.reset_missed_calls(host_id)

    with_presence(redis_presence, scenario)


# ---------------------------------------------------------------- event handling


class FakePresence:
    def __init__(self, live=0, streak=0):
        self.live = live
        self.streak = streak
        self.calls = []

    async def live_connection_count(self, host_id):
        return self.live

    async def record_missed_call(self, host_id):
        self.streak += 1
        return self.streak

    async def reset_missed_calls(self, host_id):
        self.calls.append("reset")
        self.streak = 0

    async def set_host_availability(self, host_id, accepting, *, user_id):
        self.calls.append(("availability", accepting))

    async def register_push_presence(self, host_id, user_id):
        self.calls.append("push_on")

    async def unregister_push_presence(self, host_id):
        self.calls.append("push_off")


class FakePush:
    def __init__(self, dead=()):
        self.dead = set(dead)
        self.sent = []

    async def send_incoming_call(self, targets, data):
        self.sent.append(("ring", [t.id for t in targets]))
        return PushOutcome(sent_ids=[t.id for t in targets if t.id not in self.dead], dead=[t.id for t in targets if t.id in self.dead])

    async def send_call_ended(self, targets, call_id):
        self.sent.append(("ended", call_id))
        return PushOutcome()

    async def send_notice(self, targets, *, title, body, kind):
        self.sent.append(("notice", kind))
        return PushOutcome()


@pytest.fixture
def host_targets(monkeypatch):
    phones = [target("android", "fcm")]
    user_id = uuid4()
    monkeypatch.setattr(hb, "_resolve_user", lambda host_id: user_id)
    monkeypatch.setattr(hb, "_targets", lambda uid: list(phones))
    monkeypatch.setattr(hb, "_record", lambda outcome: None)
    return phones


def test_closed_app_rings_by_push(host_targets):
    presence, push = FakePresence(live=0), FakePush()
    run(hb.handle_host_event(presence, push, "incoming_call", str(uuid4()), call_data()))
    assert push.sent == [("ring", [host_targets[0].id])]
    assert presence.calls == []


def test_open_app_rings_in_app_without_push(host_targets):
    presence, push = FakePresence(live=1), FakePush()
    run(hb.handle_host_event(presence, push, "incoming_call", str(uuid4()), call_data()))
    assert push.sent == []


def test_unreachable_phone_turns_calls_off(host_targets):
    presence, push = FakePresence(live=0), FakePush(dead={host_targets[0].id})
    run(hb.handle_host_event(presence, push, "incoming_call", str(uuid4()), call_data()))
    assert ("availability", False) in presence.calls and "push_off" in presence.calls


def test_three_missed_calls_turn_calls_off_and_tell_the_host(host_targets, monkeypatch):
    monkeypatch.setattr(settings, "HOST_MISSED_CALLS_LIMIT", 3)
    presence, push = FakePresence(), FakePush()
    for _ in range(2):
        run(hb.handle_host_event(presence, push, "call_timeout", str(uuid4()), {"call_id": "c"}))
    assert ("availability", False) not in presence.calls
    run(hb.handle_host_event(presence, push, "call_timeout", str(uuid4()), {"call_id": "c"}))
    assert ("availability", False) in presence.calls and "push_off" in presence.calls
    assert ("notice", "calls_turned_off") in push.sent
    assert push.sent.count(("ended", "c")) == 3


def test_cancelled_call_stops_ringing(host_targets):
    presence, push = FakePresence(), FakePush()
    run(hb.handle_host_event(presence, push, "call_cancelled", str(uuid4()), {"call_id": "c9"}))
    assert push.sent == [("ended", "c9")] and presence.streak == 0


def test_other_events_are_ignored(host_targets):
    presence, push = FakePresence(), FakePush()
    run(hb.handle_host_event(presence, push, "call_ended", str(uuid4()), {"call_id": "c"}))
    assert push.sent == []


def test_availability_change_registers_or_drops_push_presence(monkeypatch):
    monkeypatch.setattr(hb, "_can_ring", lambda user_id: True)
    presence = FakePresence()
    run(hb.after_availability_change(presence, host_id=uuid4(), user_id=uuid4(), accepting=True))
    assert presence.calls == ["reset", "push_on"]

    presence = FakePresence()
    run(hb.after_availability_change(presence, host_id=uuid4(), user_id=uuid4(), accepting=False))
    assert presence.calls == ["push_off"]

    monkeypatch.setattr(hb, "_can_ring", lambda user_id: False)
    presence = FakePresence()
    run(hb.after_availability_change(presence, host_id=uuid4(), user_id=uuid4(), accepting=True))
    assert presence.calls == ["reset", "push_off"]  # no phone can ring: app-open only
