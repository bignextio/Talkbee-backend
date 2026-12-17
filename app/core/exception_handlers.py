
from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.exceptions import LocalizedHTTPException
from app.core.localization import detect_language, translate


VALIDATION_MESSAGE_KEYS = {
    "missing": "validation.required",
    "string_type": "validation.invalid_string",
    "string_unicode": "validation.invalid_string",
    "int_type": "validation.invalid_integer",
    "int_parsing": "validation.invalid_integer",
    "int_from_float": "validation.invalid_integer",
    "int_parsing_size": "validation.invalid_integer",
    "bool_type": "validation.invalid_boolean",
    "bool_parsing": "validation.invalid_boolean",
    "uuid_type": "validation.invalid_uuid",
    "uuid_parsing": "validation.invalid_uuid",
    "uuid_version": "validation.invalid_uuid",
    "datetime_type": "validation.invalid_datetime",
    "datetime_parsing": "validation.invalid_datetime",
    "datetime_from_date_parsing": "validation.invalid_datetime",
    "datetime_object_invalid": "validation.invalid_datetime",
    "date_type": "validation.invalid_datetime",
    "date_parsing": "validation.invalid_datetime",
    "date_from_datetime_parsing": "validation.invalid_datetime",
    "string_too_short": "validation.string_too_short",
    "string_too_long": "validation.string_too_long",
    "greater_than": "validation.greater_than",
    "greater_than_equal": "validation.greater_than_equal",
    "less_than": "validation.less_than",
    "less_than_equal": "validation.less_than_equal",
    "literal_error": "validation.invalid_choice",
    "enum": "validation.invalid_choice",
    "extra_forbidden": "validation.extra_forbidden",
    "model_type": "validation.invalid_body",
    "model_attributes_type": "validation.invalid_body",
    "dict_type": "validation.invalid_body",
    "json_invalid": "validation.invalid_json",
}


VALIDATION_MESSAGE_PARAMS = {
    "validation.string_too_short": ("min_length",),
    "validation.string_too_long": ("max_length",),
    "validation.greater_than": ("gt",),
    "validation.greater_than_equal": ("ge",),
    "validation.less_than": ("lt",),
    "validation.less_than_equal": ("le",),
    "validation.invalid_choice": ("expected",),
}


async def localized_http_exception_handler(
    request: Request,
    exc: LocalizedHTTPException,
):
    """Translate HTTP exception messages into the requested language."""

    language = detect_language(
        request.headers.get("Accept-Language")
    )

    exc.detail = translate(
        exc.message_key,
        language,
        **exc.message_params,
    )

    return await http_exception_handler(request, exc)


def localize_validation_error(
    error: dict,
    language: str,
) -> dict:
    """Translate a request validation error safely."""

    error_type = error.get("type", "unknown")
    context = error.get("ctx") or {}
    location = error.get("loc", ())

    message_key = VALIDATION_MESSAGE_KEYS.get(
        error_type,
        "validation.invalid_input",
    )

    # Recognize the existing support ticket custom validator.
    if (
        error_type == "value_error"
        and location
        and location[-1] == "message"
        and str(context.get("error", ""))
        == "Message must not be blank"
    ):
        message_key = "validation.message_blank"

    required_params = VALIDATION_MESSAGE_PARAMS.get(
        message_key,
        (),
    )

    params = {}

    for name in required_params:
        value = context.get(name)

        if name == "expected":
            valid = isinstance(value, str) and bool(value)
        else:
            valid = type(value) in (int, float)

        if not valid:
            message_key = "validation.invalid_input"
            params = {}
            break

        params[name] = value

    message = translate(
        message_key,
        language,
        **params,
    )

    # Preserve machine-readable error identifiers and locations.
    # Do not return raw request inputs or parser exceptions.
    result = {
        "type": error_type,
        "loc": list(location),
        "msg": message,
    }

    # Preserve only the context required for known constraints.
    if params:
        result["ctx"] = params

    return result


SENSITIVE_VALIDATION_FIELDS = {
    "/api/v1/account/deletion-status": frozenset(),
    "/api/v1/account/recovery-status": frozenset({"id_token"}),
    "/api/v1/account/cancel-deletion": frozenset({"recovery_token"}),
    "/api/v1/account/send-deletion-otp": frozenset({
        "email",
    }),
    "/api/v1/account/verify-deletion-otp": frozenset({
        "otp",
    }),
    "/api/v1/account/delete-request": frozenset({
        "deletion_authorization_token",
        "reason",
        "feedback",
    }),
}


def _protect_sensitive_validation_location(
    error: dict,
    allowed_fields: frozenset[str],
) -> dict:
    """Prevent user-controlled field names from being reflected."""

    location = error.get("loc", [])

    safe_location = ["body"]

    if (
        error.get("type") != "extra_forbidden"
        and len(location) == 2
        and location[0] == "body"
        and isinstance(location[1], str)
        and location[1] in allowed_fields
    ):
        safe_location.append(location[1])

    protected = dict(error)
    protected["loc"] = safe_location

    return protected


async def localized_request_validation_handler(
    request: Request,
    exc: RequestValidationError,
):
    """Return localized HTTP 422 request validation errors."""

    language = detect_language(
        request.headers.get("Accept-Language")
    )

    errors = [
        localize_validation_error(error, language)
        for error in exc.errors()
    ]

    route = request.scope.get("route")

    route_path = getattr(
        route,
        "path",
        request.url.path,
    )

    allowed_fields = SENSITIVE_VALIDATION_FIELDS.get(
        route_path
    )

    headers = None

    if allowed_fields is not None:
        errors = [
            _protect_sensitive_validation_location(
                error,
                allowed_fields,
            )
            for error in errors
        ]

        headers = {"Cache-Control": "no-store"}

    return JSONResponse(
        status_code=422,
        content={"detail": errors},
        headers=headers,
    )


async def localized_framework_http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
):
    """Localize standard framework-generated HTTP errors."""

    message_keys = {
        (404, "Not Found"): "http.not_found",
        (405, "Method Not Allowed"): "http.method_not_allowed",
    }

    message_key = None

    if isinstance(exc.detail, str):
        message_key = message_keys.get(
            (exc.status_code, exc.detail)
        )

    if message_key is None:
        return await http_exception_handler(request, exc)

    language = detect_language(
        request.headers.get("Accept-Language")
    )

    localized_exception = StarletteHTTPException(
        status_code=exc.status_code,
        detail=translate(message_key, language),
        headers=exc.headers,
    )

    return await http_exception_handler(
        request,
        localized_exception,
    )
