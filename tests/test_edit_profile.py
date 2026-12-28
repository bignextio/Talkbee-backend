"""Edit Profile: name, spoken languages and photo (Cloudflare R2), and the
languages on host cards.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database; each runs inside a
rolled-back transaction.
"""
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Host, User
from app.schemas.profile import ProfileUpdate
from app.services import profile_photo, r2_storage

PUBLIC = "https://media.example.com"


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def _jpeg(width=200, height=200, exif=True) -> bytes:
    sof = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([1, 1, 0x11, 0])
    parts = [b"\xff\xd8", _segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")]
    if exif:
        parts += [_segment(0xE1, b"Exif\x00\x00GPS 9.93N 76.26E"), _segment(0xFE, b"taken at home")]
    parts += [_segment(0xDB, bytes(65)), _segment(0xC0, sof), _segment(0xC4, bytes(20)),
              _segment(0xDA, bytes([1, 1, 0, 0, 0x3F, 0])), b"\x12\x34\x56", b"\xff\xd9"]
    return b"".join(parts)


# --- pure -------------------------------------------------------------------------------

def test_clean_jpeg_drops_metadata_and_keeps_the_image():
    cleaned = profile_photo.clean_jpeg(_jpeg())
    assert b"GPS" not in cleaned and b"taken at home" not in cleaned
    assert cleaned == profile_photo.clean_jpeg(cleaned) == _jpeg(exif=False)
    assert cleaned.endswith(b"\x12\x34\x56\xff\xd9")


def test_clean_jpeg_rejects_other_files():
    for bad in (b"\x89PNG\r\n\x1a\n" + bytes(100), b"", _jpeg()[:40], _jpeg(width=20), _jpeg(height=5000)):
        with pytest.raises(profile_photo.InvalidPhoto):
            profile_photo.clean_jpeg(bad)


def test_sigv4_matches_aws_signer():
    pytest.importorskip("botocore")
    from botocore.auth import S3SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    headers = {"content-type": "image/jpeg", "cache-control": "public, max-age=31536000, immutable"}
    request = AWSRequest(
        method="PUT", url="https://acct.r2.cloudflarestorage.com/bucket/avatars/u/1.jpg", data=b"photo",
        headers=dict(headers),
    )
    S3SigV4Auth(Credentials("AKID", "secret"), "s3", "auto").add_auth(request)
    signed_at = datetime.strptime(request.headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    ours = r2_storage.signed_headers(
        "PUT", "acct.r2.cloudflarestorage.com", "/bucket/avatars/u/1.jpg", b"photo", headers,
        access_key="AKID", secret_key="secret", now=signed_at,
    )
    assert ours["authorization"] == request.headers["Authorization"]


def test_profile_update_validation():
    assert ProfileUpdate(name="  Anjali   Menon ").name == "Anjali Menon"
    for bad in ({}, {"name": " "}, {"name": "x" * 41}, {"languages": []}, {"email": "x@y.z"}):
        with pytest.raises(ValidationError):
            ProfileUpdate(**bad)


@pytest.fixture
def r2(monkeypatch):
    """R2 configured, with uploads and deletes recorded instead of sent."""
    monkeypatch.setattr(settings, "R2_ACCOUNT_ID", "acct")
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "AKID")
    monkeypatch.setattr(settings, "R2_SECRET_ACCESS_KEY", SecretStr("secret"))
    monkeypatch.setattr(settings, "R2_BUCKET", "emotalker-media")
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", PUBLIC)
    stored, deleted = {}, []

    def put(key, body, content_type):
        stored[key] = (body, content_type)
        return r2_storage.public_url(key)

    monkeypatch.setattr(r2_storage, "put", put)
    monkeypatch.setattr(r2_storage, "delete", deleted.append)
    monkeypatch.setattr(r2_storage, "public_status", lambda url: 200)
    return stored, deleted


def test_a_photo_phones_cant_load_is_not_saved(r2, monkeypatch):
    stored, deleted = r2
    monkeypatch.setattr(r2_storage, "public_status", lambda url: 403)
    with pytest.raises(r2_storage.R2Unavailable):
        profile_photo.store(uuid4(), _jpeg())
    assert deleted == list(stored)


def test_the_private_s3_endpoint_is_not_a_public_url(r2, monkeypatch):
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", "https://acct.r2.cloudflarestorage.com/emotalker-media")
    assert not settings.r2_configured
    assert "public" in settings.r2_public_base_problem
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", "https://pub-abc.r2.dev")
    assert settings.r2_configured and settings.r2_public_base_problem is None


def test_only_our_own_old_photos_are_deleted(r2):
    _, deleted = r2
    user = uuid4()
    profile_photo.remove_old(user, f"{PUBLIC}/avatars/{user}/a.jpg")
    profile_photo.remove_old(user, f"{PUBLIC}/avatars/{uuid4()}/b.jpg")
    profile_photo.remove_old(user, "https://lh3.googleusercontent.com/a/photo")
    profile_photo.remove_old(user, None)
    assert deleted == [f"avatars/{user}/a.jpg"]


# --- database ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    yield engine
    engine.dispose()


@pytest.fixture
def db(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: session
        try:
            yield session
        finally:
            for dependency in (get_db, get_current_user):
                app.dependency_overrides.pop(dependency, None)
            session.close()
            outer.rollback()


def _user(db, *, host=False, photo=None):
    user = User(email=f"u-{uuid4().hex}@example.test", name="Old Name", is_active=True,
                profile_picture=photo, languages=["en"])
    db.add(user)
    db.flush()
    if host:
        db.add(Host(user_id=user.id, display_name="Old Name", profile_picture=photo))
        db.flush()
    app.dependency_overrides[get_current_user] = lambda: user
    return user


def test_edit_name_and_languages_updates_the_host_card(db):
    user = _user(db, host=True)
    client = TestClient(app)
    response = client.patch("/api/v1/profile", json={"name": "Anjali", "languages": ["ML", "en"]})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["name"] == "Anjali"
    assert response.json()["data"]["languages"] == ["ml", "en"]
    host = db.query(Host).filter(Host.user_id == user.id).one()
    assert host.display_name == "Anjali"

    card = client.get(f"/api/v1/hosts/{host.id}").json()
    assert card["display_name"] == "Anjali" and card["languages"] == ["Malayalam", "English"]


def test_edit_rejects_unknown_languages(db):
    _user(db)
    client = TestClient(app)
    assert client.patch("/api/v1/profile", json={"languages": ["xx"]}).status_code == 422
    assert client.patch("/api/v1/profile", json={}).status_code == 422
    # Not a host: only the profile changes.
    assert client.patch("/api/v1/profile", json={"name": "Ravi"}).status_code == 200


def test_photo_upload_sets_profile_and_host_photo(db, r2):
    stored, deleted = r2
    old = None
    user = _user(db, host=True)
    old = f"{PUBLIC}/avatars/{user.id}/old.jpg"
    user.profile_picture = old
    db.flush()
    client = TestClient(app)
    response = client.post("/api/v1/profile/photo", files={"photo": ("me.jpg", _jpeg(), "image/jpeg")})
    assert response.status_code == 200, response.text
    url = response.json()["data"]["profile_picture"]
    assert url.startswith(f"{PUBLIC}/avatars/{user.id}/") and url.endswith(".jpg")
    key = url[len(PUBLIC) + 1:]
    body, content_type = stored[key]
    assert b"GPS" not in body and content_type == "image/jpeg"
    assert db.query(Host).filter(Host.user_id == user.id).one().profile_picture == url
    assert deleted == [f"avatars/{user.id}/old.jpg"]

    response = client.delete("/api/v1/profile/photo")
    assert response.status_code == 200 and response.json()["data"]["profile_picture"] is None
    assert db.query(Host).filter(Host.user_id == user.id).one().profile_picture is None
    assert deleted[-1] == key


def test_photo_upload_errors(db, r2, monkeypatch):
    _user(db)
    client = TestClient(app)
    png = ("me.png", b"\x89PNG\r\n\x1a\n" + bytes(200), "image/png")
    assert client.post("/api/v1/profile/photo", files={"photo": png}).status_code == 422
    monkeypatch.setattr(settings, "PROFILE_PHOTO_MAX_BYTES", 100)
    big = ("me.jpg", _jpeg(), "image/jpeg")
    assert client.post("/api/v1/profile/photo", files={"photo": big}).status_code == 413
    monkeypatch.setattr(settings, "R2_BUCKET", "")
    assert client.post("/api/v1/profile/photo", files={"photo": big}).status_code == 503


def test_routes_are_documented():
    paths = app.openapi()["paths"]
    assert "patch" in paths["/api/v1/profile"]
    assert {"post", "delete"} <= set(paths["/api/v1/profile/photo"])
