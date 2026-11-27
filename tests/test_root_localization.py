import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize(
    "language, expected",
    [
        ("en", "Welcome to TalkBee API"),
        ("ml", "TalkBee API-ലേക്ക് സ്വാഗതം"),
        ("kn", "TalkBee API ಗೆ ಸ್ವಾಗತ"),
        ("hi", "TalkBee API में आपका स्वागत है"),
        ("ta", "TalkBee API-க்கு வரவேற்கிறோம்"),
        ("te", "TalkBee APIకి స్వాగతం"),
    ],
)
def test_root_supported_languages(language, expected):
    client = TestClient(app)

    response = client.get(
        "/",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200
    assert response.json() == {"message": expected}


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({}, "Welcome to TalkBee API"),
        ({"Accept-Language": "fr"}, "Welcome to TalkBee API"),
        ({"Accept-Language": ""}, "Welcome to TalkBee API"),
        ({"Accept-Language": "ml-IN"}, "TalkBee API-ലേക്ക് സ്വാഗതം"),
        ({"Accept-Language": "en-US"}, "Welcome to TalkBee API"),
        (
            {"Accept-Language": "en;q=0.5,ml;q=0.9"},
            "TalkBee API-ലേക്ക് സ്വാഗതം",
        ),
    ],
)
def test_root_language_detection(headers, expected):
    client = TestClient(app)

    response = client.get("/", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"message": expected}
