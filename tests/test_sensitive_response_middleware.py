import logging

import pytest

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.core.sensitive_response_middleware import (
    SensitiveResponseMiddleware,
)
from app.core.localization import translate


SENSITIVE_PATHS = [
    "/api/v1/account/deletion-status",
    "/api/v1/account/recovery-status",
    "/api/v1/account/cancel-deletion",
    "/api/v1/account/send-deletion-otp",
    "/api/v1/account/verify-deletion-otp",
    "/api/v1/account/delete-request",
]

STATUS_CODES = [
    200,
    400,
    401,
    403,
    409,
    422,
    429,
    500,
    503,
]

INTERNAL_SECRET = "sensitive-internal-test-value"


def assert_cache_protection(response):
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Pragma"] == "no-cache"
    assert response.headers["Expires"] == "0"


@pytest.mark.parametrize("path", SENSITIVE_PATHS)
@pytest.mark.parametrize("status", STATUS_CODES)
def test_sensitive_response_cache_protection(path, status):
    app = FastAPI()

    @app.post(path)
    def endpoint():
        return JSONResponse(
            status_code=status,
            content={"test": True},
            headers={
                "Cache-Control": "public, max-age=3600",
            },
        )

    app.add_middleware(
        SensitiveResponseMiddleware
    )

    with TestClient(app) as client:
        response = client.post(path)

    assert response.status_code == status
    assert response.json() == {"test": True}

    assert_cache_protection(response)


@pytest.mark.parametrize("path", SENSITIVE_PATHS)
@pytest.mark.parametrize(
    "status,headers",
    [
        (401, {"WWW-Authenticate": "Bearer"}),
        (429, {"Retry-After": "60"}),
    ],
)
def test_existing_error_headers_preserved(
    path,
    status,
    headers,
):
    app = FastAPI()

    @app.post(path)
    def endpoint():
        raise HTTPException(
            status_code=status,
            detail="Test error",
            headers=headers,
        )

    app.add_middleware(
        SensitiveResponseMiddleware
    )

    with TestClient(app) as client:
        response = client.post(path)

    assert response.status_code == status

    for key, value in headers.items():
        assert response.headers[key] == value

    assert_cache_protection(response)


@pytest.mark.parametrize("path", SENSITIVE_PATHS)
@pytest.mark.parametrize(
    "language",
    ["en", "ml", "hi", "kn", "ta", "te"],
)
def test_unexpected_error_sanitized(
    path,
    language,
    caplog,
):
    app = FastAPI()

    @app.post(path)
    def endpoint():
        raise RuntimeError(INTERNAL_SECRET)

    app.add_middleware(
        SensitiveResponseMiddleware
    )

    with caplog.at_level(logging.ERROR):
        with TestClient(app) as client:
            response = client.post(
                path,
                headers={
                    "Accept-Language": language,
                },
            )

    assert response.status_code == 500

    assert response.json()["detail"] == translate(
        "account_deletion.service_unavailable",
        language,
    )

    assert INTERNAL_SECRET not in response.text
    assert INTERNAL_SECRET not in caplog.text

    assert_cache_protection(response)


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/api/v1/profile/me",
        "/api/v1/wallet/balance",
        "/api/v1/account/delete-request-other",
    ],
)
def test_unrelated_routes_unchanged(path):
    app = FastAPI()

    @app.get(path)
    def endpoint():
        return JSONResponse(
            content={"success": True},
            headers={
                "Cache-Control": "private, max-age=60",
            },
        )

    app.add_middleware(
        SensitiveResponseMiddleware
    )

    with TestClient(app) as client:
        response = client.get(path)

    assert response.status_code == 200

    assert (
        response.headers["Cache-Control"]
        == "private, max-age=60"
    )

    assert "Pragma" not in response.headers
    assert "Expires" not in response.headers


@pytest.mark.parametrize("path", SENSITIVE_PATHS)
def test_trailing_slash_protected(path):
    app = FastAPI()

    @app.post(path)
    def endpoint():
        return {"success": True}

    app.add_middleware(
        SensitiveResponseMiddleware
    )

    with TestClient(app) as client:
        response = client.post(
            path + "/",
            follow_redirects=False,
        )

    assert response.status_code == 307

    assert_cache_protection(response)


def test_middleware_registered_in_main_application():
    from app.main import app

    assert any(
        middleware.cls is SensitiveResponseMiddleware
        for middleware in app.user_middleware
    )
