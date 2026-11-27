import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.localization import translate

LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]
GOOGLE_AUTH_URL = "/api/v1/auth/google"
SENSITIVE_TOKEN = "TEST_SENSITIVE_TOKEN_123456"


@pytest.fixture
def client():
    test_client = TestClient(app)
    yield test_client
    test_client.close()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "request_data,expected_types,message_key",
    [
        (
            {"json": {}},
            ("missing",),
            "validation.required",
        ),
        (
            {"json": {"id_token": 12345}},
            ("string_type",),
            "validation.invalid_string",
        ),
        (
            {"json": [SENSITIVE_TOKEN]},
            ("model_attributes_type", "model_type", "dict_type"),
            "validation.invalid_body",
        ),
        (
            {"content": '{"id_token": "' + SENSITIVE_TOKEN},
            ("json_invalid",),
            "validation.invalid_json",
        ),
        (
            {"json": {"id_token": {"secret": SENSITIVE_TOKEN}}},
            ("string_type",),
            "validation.invalid_string",
        ),
    ],
)
def test_localized_validation_errors(
    client, language, request_data, expected_types, message_key
):
    response = client.post(
        GOOGLE_AUTH_URL,
        headers={
            "Accept-Language": language,
            "Content-Type": "application/json",
        },
        **request_data,
    )

    assert response.status_code == 422

    errors = response.json()["detail"]

    assert isinstance(errors, list)
    assert errors

    error = errors[0]

    assert error["type"] in expected_types
    assert error["msg"] == translate(message_key, language)
    assert isinstance(error["loc"], list)

    for item in errors:
        assert "input" not in item

    assert SENSITIVE_TOKEN not in response.text


@pytest.mark.parametrize(
    "headers,expected_language",
    [
        ({}, "en"),
        ({"Accept-Language": "fr"}, "en"),
        ({"Accept-Language": "invalid"}, "en"),
        ({"Accept-Language": "ml-IN"}, "ml"),
        ({"Accept-Language": "ta-IN"}, "ta"),
        ({"Accept-Language": "en;q=0.5, hi;q=0.9"}, "hi"),
    ],
)
def test_validation_language_detection(
    client, headers, expected_language
):
    response = client.post(
        GOOGLE_AUTH_URL,
        json={},
        headers=headers,
    )

    assert response.status_code == 422

    error = response.json()["detail"][0]

    assert error["type"] == "missing"
    assert error["loc"] == ["body", "id_token"]
    assert error["msg"] == translate(
        "validation.required", expected_language
    )
    assert "input" not in error


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "error_type,message_key,context",
    [
        (
            "int_type",
            "validation.invalid_integer",
            {},
        ),
        (
            "int_parsing",
            "validation.invalid_integer",
            {},
        ),
        (
            "bool_type",
            "validation.invalid_boolean",
            {},
        ),
        (
            "bool_parsing",
            "validation.invalid_boolean",
            {},
        ),
        (
            "uuid_type",
            "validation.invalid_uuid",
            {},
        ),
        (
            "uuid_parsing",
            "validation.invalid_uuid",
            {},
        ),
        (
            "datetime_parsing",
            "validation.invalid_datetime",
            {},
        ),
        (
            "datetime_from_date_parsing",
            "validation.invalid_datetime",
            {},
        ),
        (
            "string_too_short",
            "validation.string_too_short",
            {"min_length": 1},
        ),
        (
            "string_too_long",
            "validation.string_too_long",
            {"max_length": 255},
        ),
        (
            "greater_than",
            "validation.greater_than",
            {"gt": 0},
        ),
        (
            "greater_than_equal",
            "validation.greater_than_equal",
            {"ge": 1},
        ),
        (
            "less_than",
            "validation.less_than",
            {"lt": 100},
        ),
        (
            "less_than_equal",
            "validation.less_than_equal",
            {"le": 100},
        ),
        (
            "enum",
            "validation.invalid_choice",
            {"expected": "'audio' or 'video'"},
        ),
        (
            "literal_error",
            "validation.invalid_choice",
            {"expected": "'asc' or 'desc'"},
        ),
        (
            "extra_forbidden",
            "validation.extra_forbidden",
            {},
        ),
        (
            "unknown_validation_type",
            "validation.invalid_input",
            {},
        ),
    ],
)
def test_validation_error_mapping(
    language,
    error_type,
    message_key,
    context,
):
    from app.core.exception_handlers import (
        localize_validation_error,
    )

    original_error = {
        "type": error_type,
        "loc": ("body", "test_field"),
        "msg": "Original English validation error",
        "input": SENSITIVE_TOKEN,
        "ctx": context,
    }

    result = localize_validation_error(
        original_error,
        language,
    )

    assert result["type"] == error_type

    assert result["loc"] == [
        "body",
        "test_field",
    ]

    assert result["msg"] == translate(
        message_key,
        language,
        **context,
    )

    assert "input" not in result

    if context:
        assert result["ctx"] == context
    else:
        assert "ctx" not in result

    assert SENSITIVE_TOKEN not in str(result)


@pytest.mark.parametrize("language", LANGUAGES)
def test_blank_support_message_localization(language):
    from app.core.exception_handlers import (
        localize_validation_error,
    )

    error = {
        "type": "value_error",
        "loc": ("body", "message"),
        "msg": "Value error, Message must not be blank",
        "input": "   ",
        "ctx": {
            "error": ValueError(
                "Message must not be blank"
            )
        },
    }

    result = localize_validation_error(
        error,
        language,
    )

    assert result["msg"] == translate(
        "validation.message_blank",
        language,
    )

    assert result["type"] == "value_error"
    assert result["loc"] == ["body", "message"]
    assert "input" not in result
    assert "ctx" not in result


@pytest.mark.parametrize("language", LANGUAGES)
def test_unknown_custom_validation_error(language):
    from app.core.exception_handlers import (
        localize_validation_error,
    )

    error = {
        "type": "value_error",
        "loc": ("body", "test_field"),
        "msg": SENSITIVE_TOKEN,
        "input": SENSITIVE_TOKEN,
        "ctx": {
            "error": ValueError(SENSITIVE_TOKEN)
        },
    }

    result = localize_validation_error(
        error,
        language,
    )

    assert result["msg"] == translate(
        "validation.invalid_input",
        language,
    )

    assert "input" not in result
    assert "ctx" not in result
    assert SENSITIVE_TOKEN not in str(result)


@pytest.mark.parametrize("language", LANGUAGES)
def test_missing_validation_context_fallback(language):
    from app.core.exception_handlers import (
        localize_validation_error,
    )

    error = {
        "type": "greater_than",
        "loc": ("body", "amount"),
        "msg": "Invalid amount",
        "input": SENSITIVE_TOKEN,
    }

    result = localize_validation_error(
        error,
        language,
    )

    assert result["msg"] == translate(
        "validation.invalid_input",
        language,
    )

    assert "input" not in result
    assert "ctx" not in result
