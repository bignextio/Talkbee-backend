
from unittest.mock import MagicMock

from app.models.user import User
from app.services.google_user_service import (
    get_or_create_google_user,
)


def test_existing_google_user_does_not_create_duplicate():
    google_user = {
        "google_id": "google_test_123",
        "email": "john@gmail.com",
        "name": "John David",
        "profile_picture": None,
    }

    existing_user = User(
        google_id="google_test_123",
        email="john@gmail.com",
        name="John David",
        is_active=True,
    )

    db = MagicMock()
    db.scalar.return_value = existing_user

    user, is_new_user = get_or_create_google_user(
        db,
        google_user,
    )

    assert user is existing_user
    assert is_new_user is False
    db.add.assert_not_called()
