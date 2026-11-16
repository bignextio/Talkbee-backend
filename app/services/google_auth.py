
import os

from dotenv import load_dotenv
from fastapi import HTTPException, status
from google.auth.transport import requests
from google.oauth2 import id_token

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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google ID token",
        ) from exc

    if payload.get("email_verified") is not True:
        raise HTTPException(
            status_code=401,
            detail="Google email is not verified",
        )

    google_id = payload.get("sub")
    email = payload.get("email")

    if not google_id or not email:
        raise HTTPException(
            status_code=401,
            detail="Missing Google user information",
        )

    return {
        "google_id": google_id,
        "email": email,
        "name": payload.get("name"),
        "profile_picture": payload.get("picture"),
    }
