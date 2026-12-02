"""Host-rating migration constraints on a migrated disposable PostgreSQL DB."""
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import SmallInteger, Text, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Call, Host, User


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if not inspect(engine).has_table("host_ratings"):
        engine.dispose()
        pytest.fail("Test database must be migrated through host ratings revision 737d233ea721")
    yield engine
    engine.dispose()


@pytest.fixture
def rating_context(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            caller = User(email=f"rating-caller-{uuid4().hex}@example.test")
            host_user = User(email=f"rating-host-{uuid4().hex}@example.test")
            db.add_all([caller, host_user])
            db.flush()
            host = Host(user_id=host_user.id)
            db.add(host)
            db.flush()
            call = Call(caller_id=caller.id, host_id=host.id, room_name=uuid4().hex,
                        call_type="audio", coins_per_minute=10, status="accepted",
                        connected_at=datetime.now(timezone.utc) - timedelta(seconds=90))
            db.add(call)
            db.flush()
            call.status = "ended"
            call.ended_at = datetime.now(timezone.utc)
            call.duration_seconds = 90
            db.flush()
            yield db, call, caller, host
        finally:
            db.close()
            outer.rollback()


def insert_rating(db, call, caller, host, *, rating=5, review=None, **overrides):
    values = {"call_id": call.id, "user_id": caller.id, "host_id": host.id,
              "rating": rating, "review": review, **overrides}
    return db.execute(text("""
        INSERT INTO host_ratings (call_id,user_id,host_id,rating,review)
        VALUES (:call_id,:user_id,:host_id,:rating,:review) RETURNING *
    """), values).mappings().one()


def test_host_rating_schema_and_indexes(pg_engine):
    inspector = inspect(pg_engine)
    columns = {col["name"]: col for col in inspector.get_columns("host_ratings")}
    assert set(columns) == {"id", "call_id", "user_id", "host_id", "rating", "review", "created_at", "updated_at"}
    assert isinstance(columns["rating"]["type"], SmallInteger)
    assert isinstance(columns["review"]["type"], Text)
    assert columns["review"]["nullable"] is True
    assert all(not col["nullable"] for name, col in columns.items() if name != "review")
    for name in ("id", "call_id", "user_id", "host_id"):
        assert columns[name]["type"].python_type is UUID
    assert inspector.get_pk_constraint("host_ratings")["constrained_columns"] == ["id"]
    assert {tuple(fk["constrained_columns"]): fk["referred_table"] for fk in inspector.get_foreign_keys("host_ratings")} == {
        ("call_id",): "calls", ("user_id",): "users", ("host_id",): "hosts",
    }
    indexed = {tuple(index["column_names"]): index["unique"] for index in inspector.get_indexes("host_ratings")}
    assert indexed[("call_id",)] is True
    assert ("host_id",) in indexed and ("user_id",) in indexed


@pytest.mark.parametrize("rating", [1, 2, 3, 4, 5])
def test_valid_ratings_defaults_and_optional_review(rating_context, rating):
    db, call, caller, host = rating_context
    row = insert_rating(db, call, caller, host, rating=rating)
    assert isinstance(row["id"], UUID)
    assert row["rating"] == rating
    assert row["review"] is None
    assert row["created_at"].tzinfo is not None
    assert row["updated_at"].tzinfo is not None


def test_written_review_and_updated_timestamp(rating_context):
    db, call, caller, host = rating_context
    row = insert_rating(db, call, caller, host, review="Helpful conversation")
    assert row["review"] == "Helpful conversation"
    updated = db.execute(text("UPDATE host_ratings SET review=:review, rating=4 WHERE id=:id RETURNING *"),
                         {"id": row["id"], "review": "Updated feedback"}).mappings().one()
    assert updated["review"] == "Updated feedback"
    assert updated["rating"] == 4
    assert updated["created_at"] == row["created_at"]
    assert updated["updated_at"] > row["updated_at"]


@pytest.mark.parametrize("rating", [0, 6, -1, None])
def test_invalid_ratings_rejected(rating_context, rating):
    db, call, caller, host = rating_context
    with pytest.raises(IntegrityError), db.begin_nested():
        insert_rating(db, call, caller, host, rating=rating)


def test_duplicate_rating_for_same_call_is_rejected(rating_context):
    db, call, caller, host = rating_context
    insert_rating(db, call, caller, host)
    with pytest.raises(IntegrityError), db.begin_nested():
        insert_rating(db, call, caller, host, rating=3)


@pytest.mark.parametrize("field", ["call_id", "user_id", "host_id"])
@pytest.mark.parametrize("value", [None, "missing_uuid"])
def test_foreign_keys_required_and_must_exist(rating_context, field, value):
    db, call, caller, host = rating_context
    with pytest.raises(IntegrityError), db.begin_nested():
        insert_rating(db, call, caller, host, **{field: uuid4() if value == "missing_uuid" else None})
