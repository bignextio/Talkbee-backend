"""Cloudflare TURN credential API and service tests.

Cloudflare is replaced by httpx.MockTransport and auth by a dependency
override: no real credentials, network or database are needed.
"""

import json
import logging
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.core.config import Settings, settings
from app.core.dependencies import get_current_user
from app.main import app
from app.models.user import User
from app.services.cloudflare_turn_service import (
    CloudflareTurnService,
    TurnError,
    get_turn_service,
    parse_ice_servers,
)

KEY_ID = "0123456789abcdef0123456789abcdef"
TOKEN = "k1-turn-api-token-must-never-leak"
USERNAME = "g26b1074e1.temporary-username-never-logged"
CREDENTIAL = "4009f81678411368b3575b02745c838c-never-logged"

STUN = {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:443"]}
TURN = {
    "urls": [
        "turn:turn.cloudflare.com:3478?transport=udp",
        "turn:turn.cloudflare.com:3478?transport=tcp",
        "turns:turn.cloudflare.com:5349?transport=tcp",
        "turn:turn.cloudflare.com:443?transport=udp",
        "turn:turn.cloudflare.com:80?transport=tcp",
        "turns:turn.cloudflare.com:443?transport=tcp",
    ],
    "username": USERNAME,
    "credential": CREDENTIAL,
}
OK_BODY = {"iceServers": [STUN, TURN]}
URL = "/api/v1/turn/credentials"


class FakeRedis:
    def __init__(self):
        self.allowed = True
        self.fail = False
        self.keys: list[str] = []

    async def eval(self, script, numkeys, key, max_requests, window):
        if self.fail:
            from redis.exceptions import ConnectionError as RedisConnectionError

            raise RedisConnectionError("down")
        self.keys.append(key)
        return (1, window) if self.allowed else (0, 42)


class Cloudflare:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.reply = (201, OK_BODY)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.reply
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        status, body = reply
        return httpx.Response(status, json=body)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_ENABLED", True)
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_KEY_ID", KEY_ID)
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_KEY_API_TOKEN", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_TTL", 86400)

    cloudflare = Cloudflare()
    redis = FakeRedis()
    service = CloudflareTurnService(settings, transport=httpx.MockTransport(cloudflare.handler))
    user = User(id=uuid4(), email="turn-user@example.test")

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_turn_service] = lambda: service
    previous_redis = getattr(app.state, "redis", None)
    app.state.redis = redis
    try:
        yield {"api": TestClient(app), "cf": cloudflare, "redis": redis, "user": user}
    finally:
        app.dependency_overrides.clear()
        app.state.redis = previous_redis


def assert_no_secrets(text: str) -> None:
    for secret in (TOKEN, USERNAME, CREDENTIAL):
        assert secret not in text


# --- success ---------------------------------------------------------------

def test_returns_cloudflare_ice_servers(env):
    response = env["api"].get(URL)

    assert response.status_code == 200
    assert response.json() == {"success": True, "data": {"iceServers": [STUN, TURN], "ttl": 86400}}
    assert response.headers["cache-control"] == "no-store"

    (request,) = env["cf"].requests
    assert request.method == "POST"
    assert str(request.url) == (
        f"https://rtc.live.cloudflare.com/v1/turn/keys/{KEY_ID}/credentials/generate-ice-servers"
    )
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"ttl": 86400}
    assert env["redis"].keys == [f"talkbee:turn:credentials:{env['user'].id}"]


def test_response_never_contains_turn_key(env):
    body = env["api"].get(URL).text
    assert TOKEN not in body
    assert KEY_ID not in body


def test_each_request_generates_fresh_credentials(env):
    env["api"].get(URL)
    env["api"].get(URL)
    assert len(env["cf"].requests) == 2


def test_configured_ttl_is_sent_and_returned(env, monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_TTL", 3600)
    response = env["api"].get(URL)
    assert response.json()["data"]["ttl"] == 3600
    assert json.loads(env["cf"].requests[0].content) == {"ttl": 3600}


def test_accepts_200_and_string_urls(env):
    env["cf"].reply = (200, {"iceServers": [{"urls": "stun:stun.cloudflare.com:3478"}, TURN]})
    response = env["api"].get(URL)
    assert response.status_code == 200
    assert response.json()["data"]["iceServers"][0] == {"urls": ["stun:stun.cloudflare.com:3478"]}


def test_unknown_fields_from_cloudflare_are_dropped(env):
    env["cf"].reply = (201, {"iceServers": [STUN, {**TURN, "internal": "x"}], "extra": 1})
    data = env["api"].get(URL).json()["data"]
    assert set(data) == {"iceServers", "ttl"}
    assert set(data["iceServers"][1]) == {"urls", "username", "credential"}


# --- auth and rate limit ---------------------------------------------------

def test_requires_authentication(env):
    app.dependency_overrides.pop(get_current_user)
    response = env["api"].get(URL)
    assert response.status_code == 401
    assert env["cf"].requests == []


def test_invalid_token_is_rejected(env):
    app.dependency_overrides.pop(get_current_user)
    response = env["api"].get(URL, headers={"Authorization": "Bearer not-a-jwt"})
    assert response.status_code == 401
    assert env["cf"].requests == []


def test_rate_limit_exceeded(env):
    env["redis"].allowed = False
    response = env["api"].get(URL)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "42"
    assert env["cf"].requests == []


def test_rate_limiter_down_does_not_block_calls(env):
    env["redis"].fail = True
    assert env["api"].get(URL).status_code == 200


# --- configuration ---------------------------------------------------------

def test_turn_disabled(env, monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_TURN_ENABLED", False)
    response = env["api"].get(URL)
    assert response.status_code == 503
    assert response.json() == {"detail": "Calling relay is temporarily unavailable. Please try again later."}
    assert env["cf"].requests == []
    assert env["redis"].keys == []


@pytest.mark.parametrize("field,value", [
    ("CLOUDFLARE_TURN_KEY_ID", ""),
    ("CLOUDFLARE_TURN_KEY_API_TOKEN", SecretStr("  ")),
])
def test_missing_configuration(env, monkeypatch, caplog, field, value):
    monkeypatch.setattr(settings, field, value)
    with caplog.at_level(logging.DEBUG):
        response = env["api"].get(URL)
    assert response.status_code == 503
    assert env["cf"].requests == []
    assert "CLOUDFLARE_TURN_KEY_API_TOKEN is missing" in caplog.text
    assert_no_secrets(caplog.text + response.text)


@pytest.mark.parametrize("ttl", [59, 0, -1, 172801])
def test_ttl_outside_cloudflare_limits_is_rejected(ttl):
    with pytest.raises(ValidationError):
        Settings(CLOUDFLARE_TURN_TTL=ttl)


@pytest.mark.parametrize("ttl", [60, 86400, 172800])
def test_ttl_within_limits_is_accepted(ttl):
    assert Settings(CLOUDFLARE_TURN_TTL=ttl).CLOUDFLARE_TURN_TTL == ttl


def test_key_id_cannot_inject_a_path():
    with pytest.raises(ValidationError):
        Settings(CLOUDFLARE_TURN_KEY_ID="../../accounts/x")


def test_turn_is_off_by_default():
    assert Settings.model_fields["CLOUDFLARE_TURN_ENABLED"].default is False


# --- Cloudflare failures ---------------------------------------------------

@pytest.mark.parametrize("status", [401, 403, 404])
def test_invalid_cloudflare_credentials(env, caplog, status):
    env["cf"].reply = (status, {"errors": [{"message": f"bad token {TOKEN}"}]})
    with caplog.at_level(logging.DEBUG):
        response = env["api"].get(URL)
    assert response.status_code == 502
    assert response.json() == {"detail": "Calling relay could not be set up. Please try again later."}
    assert "bad token" not in response.text + caplog.text
    assert_no_secrets(caplog.text + response.text)


def test_cloudflare_server_error(env):
    env["cf"].reply = (500, {"error": "internal"})
    response = env["api"].get(URL)
    assert response.status_code == 502
    assert "internal" not in response.text


def test_cloudflare_rate_limit(env):
    env["cf"].reply = httpx.Response(429, headers={"Retry-After": "30"}, json={})
    response = env["api"].get(URL)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


@pytest.mark.parametrize("exc", [
    httpx.ReadTimeout("slow"),
    httpx.ConnectTimeout("slow"),
    httpx.ConnectError("refused"),
])
def test_cloudflare_timeout_or_unreachable(env, exc):
    env["cf"].reply = exc
    response = env["api"].get(URL)
    assert response.status_code == 503
    assert len(env["cf"].requests) == 1  # no automatic retry


@pytest.mark.parametrize("reply", [
    httpx.Response(201, content=b"<html>not json</html>"),
    (201, {}),
    (201, {"iceServers": []}),
    (201, {"iceServers": "stun:stun.cloudflare.com"}),
    (201, {"iceServers": [STUN]}),  # no TURN entry
    (201, {"iceServers": [STUN, {"urls": TURN["urls"]}]}),  # TURN without credentials
    (201, {"iceServers": [{"urls": ["https://evil.example"]}, TURN]}),
    (201, {"iceServers": [STUN, {**TURN, "credential": 123}]}),
    (201, [OK_BODY]),
])
def test_invalid_cloudflare_response(env, caplog, reply):
    env["cf"].reply = reply
    with caplog.at_level(logging.DEBUG):
        response = env["api"].get(URL)
    assert response.status_code == 502
    assert_no_secrets(caplog.text)


def test_no_credentials_in_logs_on_success(env, caplog):
    with caplog.at_level(logging.DEBUG):
        response = env["api"].get(URL)
    assert response.status_code == 200
    assert_no_secrets(caplog.text)


# --- service unit ----------------------------------------------------------

def test_parse_keeps_cloudflare_urls_verbatim():
    assert parse_ice_servers(OK_BODY) == [STUN, TURN]


def test_service_not_configured_raises_without_calling(monkeypatch):
    config = Settings(CLOUDFLARE_TURN_ENABLED=True, CLOUDFLARE_TURN_KEY_ID="", CLOUDFLARE_TURN_KEY_API_TOKEN="")
    calls = []
    service = CloudflareTurnService(config, transport=httpx.MockTransport(lambda r: calls.append(r)))
    with pytest.raises(TurnError) as raised:
        import asyncio

        asyncio.run(service.generate_ice_servers())
    assert raised.value.kind == "not_configured"
    assert calls == []


def test_secret_is_hidden_in_settings_repr():
    config = Settings(CLOUDFLARE_TURN_KEY_API_TOKEN=TOKEN)
    assert TOKEN not in repr(config)
    assert TOKEN not in str(config.model_dump())
