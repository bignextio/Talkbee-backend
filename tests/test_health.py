from unittest.mock import patch

from fastapi.testclient import TestClient
from app.main import app
from sqlalchemy.exc import OperationalError


client = TestClient(app)


def test_health_success():
    with patch("app.main.engine.connect") as mock_connect:
        response = client.get("/health")

    assert response.status_code == 200

    assert response.json() == {
        "status": "healthy",
        "service": "talkbee-backend",
        "checks": {
            "api": "healthy",
            "database": "healthy"
        }
    }

    mock_connect.assert_called_once()

def test_health_database_failure():
    with patch("app.main.engine.connect") as mock_connect:

        # Simulate PostgreSQL connection failure
        mock_connect.side_effect = OperationalError(
            "SELECT 1",
            {},
            Exception("Simulated database failure")
        )

        response = client.get("/health")

    # Verify HTTP status
    assert response.status_code == 503

    # Verify JSON response
    assert response.json() == {
        "status": "unhealthy",
        "service": "talkbee-backend",
        "checks": {
            "api": "healthy",
            "database": "unhealthy"
        }
    }

    mock_connect.assert_called_once()

def test_health_without_authentication():
    with patch("app.main.engine.connect"):
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"