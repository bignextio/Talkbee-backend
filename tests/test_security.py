
import pytest

from app.core.security import (
    hash_password,
    verify_password,
    validate_password,
)


def test_hash_password():
    password = "SecurePass@123"

    hashed = hash_password(password)

    assert hashed != password
    assert hashed.startswith("$argon2")
    assert verify_password(password, hashed)


def test_hash_is_unique():
    password = "SecurePass@123"

    hash1 = hash_password(password)
    hash2 = hash_password(password)

    assert hash1 != hash2
    assert verify_password(password, hash1)
    assert verify_password(password, hash2)


def test_verify_correct_password():
    hashed = hash_password("SecurePass@123")

    assert verify_password("SecurePass@123", hashed) is True


def test_verify_wrong_password():
    hashed = hash_password("SecurePass@123")

    assert verify_password("WrongPass@123", hashed) is False


@pytest.mark.parametrize(
    "password",
    [
        "Short1!",
        "lowercase@123",
        "UPPERCASE@123",
        "NoNumbers@",
        "NoSpecial123",
    ],
)
def test_invalid_password(password):
    with pytest.raises(ValueError):
        validate_password(password)


def test_valid_password():
    assert validate_password("SecurePass@123") is True
