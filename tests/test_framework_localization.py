
import pytest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.main import app
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import translate
from app.core.exception_handlers import (
    localized_framework_http_exception_handler,
    localized_http_exception_handler,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]


@pytest.fixture
def client():
    test_client = TestClient(app)

    try:
        yield test_client
    finally:
        test_client.close()


@pytest.mark.parametrize("language", LANGUAGES)
def test_localized_framework_404(client, language):
    response = client.get(
        "/api/v1/nonexistent-localization-test",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": translate("http.not_found", language)
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_localized_framework_405(client, language):
    response = client.post(
        "/",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 405
    assert response.json() == {
        "detail": translate(
            "http.method_not_allowed",
            language,
        )
    }

    assert "GET" in response.headers.get("Allow", "")


@pytest.mark.parametrize(
    "header,expected_language",
    [
        (None, "en"),
        ("fr", "en"),
        ("invalid", "en"),
        ("ml-IN", "ml"),
        ("ta-IN", "ta"),
        ("en;q=0.5,hi;q=0.9", "hi"),
    ],
)
@pytest.mark.parametrize(
    "method,path,status_code,message_key",
    [
        (
            "GET",
            "/api/v1/nonexistent-localization-test",
            404,
            "http.not_found",
        ),
        (
            "POST",
            "/",
            405,
            "http.method_not_allowed",
        ),
    ],
)
def test_framework_language_detection(
    client,
    header,
    expected_language,
    method,
    path,
    status_code,
    message_key,
):
    headers = {}

    if header is not None:
        headers["Accept-Language"] = header

    response = client.request(
        method,
        path,
        headers=headers,
    )

    assert response.status_code == status_code
    assert response.json() == {
        "detail": translate(
            message_key,
            expected_language,
        )
    }


@pytest.fixture
def isolated_client():
    test_app = FastAPI()

    test_app.add_exception_handler(
        StarletteHTTPException,
        localized_framework_http_exception_handler,
    )

    test_app.add_exception_handler(
        LocalizedHTTPException,
        localized_http_exception_handler,
    )

    @test_app.get("/custom")
    def custom_error():
        raise HTTPException(
            status_code=404,
            detail="Custom resource error",
            headers={"X-Test-Header": "preserved"},
        )

    @test_app.get("/structured")
    def structured_error():
        raise HTTPException(
            status_code=400,
            detail={"code": "CUSTOM_ERROR"},
        )

    @test_app.get("/unauthorized")
    def unauthorized_error():
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    @test_app.get("/localized")
    def localized_error():
        raise LocalizedHTTPException(
            status_code=404,
            message_key="common.not_found",
        )

    with TestClient(test_app) as test_client:
        yield test_client


@pytest.mark.parametrize("language", LANGUAGES)
def test_custom_error_preserved(isolated_client, language):
    response = isolated_client.get(
        "/custom",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "Custom resource error"
    }
    assert response.headers["X-Test-Header"] == "preserved"


@pytest.mark.parametrize("language", LANGUAGES)
def test_structured_error_preserved(isolated_client, language):
    response = isolated_client.get(
        "/structured",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": {"code": "CUSTOM_ERROR"}
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_authentication_header_preserved(
    isolated_client,
    language,
):
    response = isolated_client.get(
        "/unauthorized",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Authentication required"
    }
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("language", LANGUAGES)
def test_localized_exception_handler_preserved(
    isolated_client,
    language,
):
    response = isolated_client.get(
        "/localized",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": translate(
            "common.not_found",
            language,
        )
    }
