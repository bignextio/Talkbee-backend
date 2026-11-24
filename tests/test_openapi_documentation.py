"""Repository-wide checks that every registered REST operation is documented."""
from app.main import app


def test_all_rest_operations_have_complete_openapi_documentation():
    schema = app.openapi()
    declared_tags = {tag["name"] for tag in schema["tags"]}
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

        for parameter in operation.get("parameters", []):
            assert parameter.get("description"), (method, path, parameter["name"])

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
            response_content = operation["responses"][code].get("content", {}).get("application/json", {})
            assert response_content.get("schema"), (method, path, code)

    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    assert "/api/v1/calls/{call_id}/token" in schema["paths"]
