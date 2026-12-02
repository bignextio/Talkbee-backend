
import os
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Host, User


@pytest.fixture
def db():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    test_engine = create_engine(url)
    if not (test_engine.url.database or "").endswith("_test"):
        test_engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")

    try:
        with test_engine.connect() as connection:
            transaction = connection.begin()

            try:
                with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                    yield session
            finally:
                transaction.rollback()
    finally:
        test_engine.dispose()


def create_user(db):
    user = User(
        id=uuid.uuid4(),
        email=f"host-test-{uuid.uuid4().hex}@example.com",
    )
    db.add(user)
    db.flush()
    return user


def test_create_host(db):
    user = create_user(db)

    host = Host(user_id=user.id)
    db.add(host)
    db.flush()

    assert host.id is not None
    assert host.user_id == user.id
    assert host.audio_enabled is True
    assert host.video_enabled is False
    assert host.is_active is False


def test_duplicate_host_prevention(db):
    user = create_user(db)

    db.add(Host(user_id=user.id))
    db.flush()

    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(Host(user_id=user.id))
            db.flush()


@pytest.mark.parametrize(
    "audio,video",
    [
        (True, False),
        (False, True),
        (True, True),
        (False, False),
    ],
)
def test_audio_video_combinations(db, audio, video):
    user = create_user(db)

    host = Host(
        user_id=user.id,
        audio_enabled=audio,
        video_enabled=video,
        is_active=False,
    )

    db.add(host)
    db.flush()

    assert host.audio_enabled == audio
    assert host.video_enabled == video


def test_active_host_requires_media(db):
    user = create_user(db)

    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(
                Host(
                    user_id=user.id,
                    audio_enabled=False,
                    video_enabled=False,
                    is_active=True,
                )
            )
            db.flush()


def test_active_host_filtering(db):
    active_user = create_user(db)
    inactive_user = create_user(db)

    active_host = Host(
        user_id=active_user.id,
        audio_enabled=True,
        is_active=True,
    )

    inactive_host = Host(
        user_id=inactive_user.id,
        is_active=False,
    )

    db.add_all([active_host, inactive_host])
    db.flush()

    active_hosts = db.scalars(
        select(Host).where(Host.is_active.is_(True))
    ).all()

    assert active_host in active_hosts
    assert inactive_host not in active_hosts


def test_user_host_relationship(db):
    user = create_user(db)

    host = Host(user_id=user.id)
    db.add(host)
    db.flush()

    assert host.user.id == user.id
    assert user.host.id == host.id


def test_host_foreign_key(db):
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(Host(user_id=uuid.uuid4()))
            db.flush()
