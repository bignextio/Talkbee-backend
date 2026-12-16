"""Repository-wide checks that every registered REST operation is documented."""
from pathlib import Path
from app.main import app


def test_all_rest_operations_have_complete_openapi_documentation():
    schema = app.openapi()
    declared_tags = {tag["name"] for tag in schema["tags"]}
    assert len(declared_tags) == len(schema["tags"])
    operations = [
        (method, path, operation)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
    ]
    operation_ids = [operation.get("operationId") for _, _, operation in operations]
    assert len(operation_ids) == len(set(operation_ids))

    for method, path, operation in operations:
        assert operation.get("summary"), (method, path)
        assert len(operation.get("description", "").strip()) >= 30, (method, path)
        assert operation.get("tags"), (method, path)
        assert set(operation["tags"]).issubset(declared_tags), (method, path)
        assert "Request body:" in operation["description"] or "requestBody" in operation, (method, path)
        if operation.get("security"):
            assert "Bearer access token" in operation["description"]
            assert "401" in operation["responses"]

        for parameter in operation.get("parameters", []):
            assert parameter.get("description"), (method, path, parameter["name"])

        language_parameters = [
            parameter for parameter in operation.get("parameters", [])
            if parameter.get("in") == "header" and parameter.get("name") == "Accept-Language"
        ]
        assert len(language_parameters) == 1, (method, path)
        assert language_parameters[0]["required"] is False
        assert "ml" in (
            language_parameters[0].get("description", "")
            + str(language_parameters[0].get("example", ""))
            + str(language_parameters[0].get("schema", {}).get("enum", []))
            + str(language_parameters[0].get("schema", {}).get("examples", []))
        )

        request = operation.get("requestBody", {}).get("content", {}).get("application/json", {})
        request_schema = request.get("schema", {})
        if "$ref" in request_schema:
            ref_name = request_schema["$ref"].rsplit("/", 1)[-1]
            request_schema = schema["components"]["schemas"][ref_name]
        if request_schema:
            assert request.get("examples") or request_schema.get("examples"), (method, path)
            for field_name, field_schema in request_schema.get("properties", {}).items():
                assert field_schema.get("description"), (method, path, field_name)

        success_codes = [code for code in ("200", "201") if code in operation["responses"]]
        for code in success_codes:
            response_contents = operation["responses"][code].get("content", {})
            response_content = response_contents.get("application/json")
            if response_content is None:
                # CSV and other non-JSON success responses document their own media type.
                response_content = next(iter(response_contents.values()), {})
            response_schema = response_content.get("schema", {})
            assert response_schema, (method, path, code)
            ref = response_schema.get("$ref")
            if ref is None and response_schema.get("type") == "array":
                ref = response_schema.get("items", {}).get("$ref")
            response_model = schema["components"]["schemas"].get(ref.rsplit("/", 1)[-1], {}) if ref else {}
            assert response_content.get("example") or response_content.get("examples") or response_model.get("examples"), (method, path, code)

    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    assert "/api/v1/calls/{call_id}/token" in schema["paths"]
    websocket_docs = Path(__file__).parents[1] / "docs" / "websocket-api.md"
    assert websocket_docs.exists() and "/api/v1/ws/host" in websocket_docs.read_text()
