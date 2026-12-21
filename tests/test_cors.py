"""App-wide CORS: the admin panel origin can call the API from a browser."""

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from tests.test_admin_api import admin_api, bearer, login  # noqa: F401  (fixture)

ADMIN_ORIGIN = "https://admin.emotalker.com"
LOGIN = "/api/v1/admin/auth/login"


def _preflight(client, path, origin=ADMIN_ORIGIN, method="POST", headers="content-type,authorization"):
    return client.options(
        path,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_admin_origin_preflight_for_login_succeeds():
    response = _preflight(TestClient(app), LOGIN)

    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == ADMIN_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "POST" in response.headers["access-control-allow-methods"]
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert "content-type" in allowed_headers and "authorization" in allowed_headers
    assert "Origin" in response.headers["vary"]


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_admin_origin_preflight_allows_every_method_the_api_uses(method):
    response = _preflight(TestClient(app), "/api/v1/admin/app-users/00000000-0000-0000-0000-000000000000", method=method)

    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == ADMIN_ORIGIN


def test_admin_origin_preflight_allows_accept_language():
    response = _preflight(TestClient(app), LOGIN, headers="content-type,accept-language")

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "origin",
    ["https://evil.example", "https://admin.emotalker.com.evil.example", "http://admin.emotalker.com"],
)
def test_unapproved_origin_gets_no_cors_permission(origin):
    client = TestClient(app)

    preflight = _preflight(client, LOGIN, origin=origin)
    simple = client.get("/health", headers={"Origin": origin})

    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-origin" not in simple.headers


def test_unlisted_request_header_is_still_rejected():
    response = _preflight(TestClient(app), LOGIN, headers="content-type,x-not-allowed")

    assert response.status_code == 400


def test_requests_without_origin_are_unaffected():
    # Mobile apps and server clients send no Origin header.
    response = TestClient(app).get("/health")

    assert "access-control-allow-origin" not in response.headers


def test_admin_login_and_authenticated_call_from_admin_origin(admin_api):  # noqa: F811
    client, _, _ = admin_api
    client.headers["Origin"] = ADMIN_ORIGIN

    response = client.post(LOGIN, json={"email": "root@example.com", "password": "RootPass123!"})

    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == ADMIN_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    tokens = response.json()
    me = client.get("/api/v1/admin/auth/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 200 and me.headers["access-control-allow-origin"] == ADMIN_ORIGIN
    refreshed = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200
    logout = client.post(
        "/api/v1/admin/auth/logout",
        headers=bearer(refreshed.json()["access_token"]),
        json={"refresh_token": refreshed.json()["refresh_token"]},
    )
    assert logout.status_code == 200, logout.text


def test_failed_login_error_is_readable_by_admin_origin(admin_api):  # noqa: F811
    client, _, _ = admin_api

    response = client.post(
        LOGIN, headers={"Origin": ADMIN_ORIGIN}, json={"email": "root@example.com", "password": "wrong"}
    )

    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == ADMIN_ORIGIN


def test_admin_origin_still_needs_a_token():
    response = TestClient(app).get("/api/v1/admin/auth/me", headers={"Origin": ADMIN_ORIGIN})

    assert response.status_code in (401, 403)


def test_cors_origins_parse_from_env_and_drop_trailing_slash():
    settings = Settings(CORS_ALLOWED_ORIGINS=" https://admin.emotalker.com/ , http://localhost:3000 ,")

    assert settings.cors_allowed_origins == ["https://admin.emotalker.com", "http://localhost:3000"]


@pytest.mark.parametrize(
    "value",
    ["*", "https://*.emotalker.com", "admin.emotalker.com", "https://admin.emotalker.com/login", "ftp://x.example"],
)
def test_cors_origins_reject_wildcards_and_malformed_entries(value):
    with pytest.raises(ValueError, match="CORS_ALLOWED_ORIGINS"):
        Settings(CORS_ALLOWED_ORIGINS=value)
