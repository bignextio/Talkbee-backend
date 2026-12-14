import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.swagger import SWAGGER_SECTIONS, HTTP_METHODS


client = TestClient(app)


def test_original_swagger():
    response = client.get("/docs")
    assert response.status_code == 200


def test_original_openapi():
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["paths"]


@pytest.mark.parametrize("section", SWAGGER_SECTIONS)
def test_section_swagger(section):
    response = client.get(f"/docs/{section}")

    assert response.status_code == 200
    assert f"/openapi/{section}.json" in response.text


@pytest.mark.parametrize(
    "section, tag",
    SWAGGER_SECTIONS.items(),
)
def test_section_openapi(section, tag):
    response = client.get(f"/openapi/{section}.json")

    assert response.status_code == 200

    schema = response.json()

    assert schema["paths"]
    assert schema["info"]["title"] == f"{app.title} - {tag}"

    for path_item in schema["paths"].values():
        for method, operation in path_item.items():
            if method in HTTP_METHODS:
                assert tag in operation.get("tags", [])


def test_invalid_swagger_section():
    response = client.get("/docs/invalid-section")
    assert response.status_code == 404


def test_invalid_openapi_section():
    response = client.get("/openapi/invalid-section.json")
    assert response.status_code == 404


def test_oauth2_redirect():
    response = client.get("/docs/oauth2-redirect")
    assert response.status_code == 200


def test_original_schema_not_modified():
    original_schema = client.get("/openapi.json").json()

    for section in SWAGGER_SECTIONS:
        response = client.get(f"/openapi/{section}.json")
        assert response.status_code == 200

    updated_schema = client.get("/openapi.json").json()

    assert original_schema == updated_schema