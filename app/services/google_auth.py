
import os

from dotenv import load_dotenv
from fastapi import status
from google.auth.transport import requests
from google.oauth2 import id_token

from app.core.exceptions import LocalizedHTTPException


load_dotenv()


def verify_google_token(token: str) -> dict:
    """Verify Google ID token and extract user details."""

    client_id = os.environ["GOOGLE_CLIENT_ID"]

    try:
        payload = id_token.verify_oauth2_token(
            token,
            requests.Request(),
            client_id,
        )

    except ValueError as exc:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            message_key="auth.invalid_google_token",
        ) from exc

    if payload.get("email_verified") is not True:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            message_key="auth.google_email_not_verified",
        )

    google_id = payload.get("sub")
    email = payload.get("email")

    if not google_id or not email:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            message_key="auth.google_user_info_missing",
        )

    return {
        "google_id": google_id,
        "email": email,
        "name": payload.get("name"),
        "profile_picture": payload.get("picture"),
        "issued_at": payload.get("iat"),
    }
