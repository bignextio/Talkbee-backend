
from pwdlib import PasswordHash

password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    """Hash a password securely using Argon2."""
    validate_password(password)
    return password_hash.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its stored hash."""
    return password_hash.verify(plain_password, hashed_password)


def validate_password(password: str) -> bool:
    """Validate minimum password requirements."""
    if len(password) < 8:
        raise ValueError("Password must contain at least 8 characters.")

    if not any(char.isupper() for char in password):
        raise ValueError("Password must contain an uppercase letter.")

    if not any(char.islower() for char in password):
        raise ValueError("Password must contain a lowercase letter.")

    if not any(char.isdigit() for char in password):
        raise ValueError("Password must contain a number.")

    if not any(not char.isalnum() for char in password):
        raise ValueError("Password must contain a special character.")

    return True
