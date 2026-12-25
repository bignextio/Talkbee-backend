"""Post-call ratings, public summaries and host integration on PostgreSQL."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import security
from app.core.database import get_db
from app.core.dependencies import get_presence_service
from app.main import app
from app.models import Call, Host, User
from app.models.host_rating import HostRating


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    assert inspect(engine).has_table("host_ratings"), "Apply the host ratings migration first"
    yield engine
    engine.dispose()


def make_users_and_host(db):
    users = [User(email=f"rating-{uuid4().hex}@example.test", name="Private User") for _ in range(3)]
    db.add_all(users)
    db.flush()
    caller, host_user, stranger = users
    host = Host(user_id=host_user.id, display_name="Public Host", audio_enabled=True,
                video_enabled=True, is_active=True, audio_coins_per_minute=10, video_coins_per_minute=20)
    db.add(host)
    db.flush()
    return caller, host_user, stranger, host


def make_call(db, caller, host, *, call_type="audio", status="ended", connected=True):
    now = datetime.now(timezone.utc)
    call = Call(caller_id=caller.id, host_id=host.id, room_name=uuid4().hex, call_type=call_type,
                coins_per_minute=10, status="accepted" if status == "ended" else status,
                connected_at=now - timedelta(seconds=120) if connected else None)
    db.add(call)
    db.flush()
    if status == "ended":
        call.status = "ended"
        call.ended_at = now - timedelta(seconds=30)
        call.duration_seconds = 90 if connected else 0
        db.flush()
    return call


def auth(user):
    return {"Authorization": f"Bearer {security.create_access_token(user.id)}"}


@pytest.fixture
def api(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        previous = app.dependency_overrides.copy()
        client = TestClient(app)
        try:
            caller, host_user, stranger, host = make_users_and_host(db)
            db.commit()
            app.dependency_overrides[get_db] = lambda: db
            yield client, db, caller, host_user, stranger, host
        finally:
            client.close()
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous)
            db.close()
            outer.rollback()


def submit(client, user, call_id, **payload):
    return client.post(f"/api/v1/calls/{call_id}/rating", headers=auth(user), json=payload)


@pytest.mark.parametrize("call_type", ["audio", "video"])
@pytest.mark.parametrize("stars", [1, 2, 3, 4, 5])
def test_caller_can_rate_completed_audio_and_video_calls(api, call_type, stars):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host, call_type=call_type)
    db.commit()
    response = submit(client, caller, call.id, rating=stars, review="  Excellent experience.  ")
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert response.json()["success"] is True
    assert data["call_id"] == str(call.id) and data["host_id"] == str(host.id)
    assert data["rating"] == stars and data["review"] == "Excellent experience."
    assert data["created_at"] and data["updated_at"]
    assert "user_id" not in data
    db.expire_all()
    row = db.get(HostRating, UUID(data["id"]))
    assert row.user_id == caller.id and row.host_id == host.id


@pytest.mark.parametrize("review", [None, "", "   "])
def test_review_is_optional_and_blank_review_is_normalized(api, review):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host)
    db.commit()
    response = submit(client, caller, call.id, rating=4, review=review)
    assert response.status_code == 201
    assert response.json()["data"]["review"] is None


@pytest.mark.parametrize("payload", [
    {}, {"rating": 0}, {"rating": 6}, {"rating": -1}, {"rating": 100},
    {"rating": None}, {"rating": True}, {"rating": False}, {"rating": "5"}, {"rating": 4.5}, {"rating": 5.0},
    {"rating": 5, "review": 123}, {"rating": 5, "user_id": str(uuid4())},
    {"rating": 5, "host_id": str(uuid4())}, {"rating": 5, "average_rating": 5},
])
def test_invalid_rating_bodies_are_rejected_without_inserting(api, payload):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host)
    db.commit()
    response = submit(client, caller, call.id, **payload)
    assert response.status_code == 422
    assert db.scalar(select(HostRating.id).where(HostRating.call_id == call.id)) is None


@pytest.mark.parametrize("status", ["initiated", "ringing", "accepted", "rejected", "cancelled", "failed"])
def test_incomplete_and_unsuccessful_calls_cannot_be_rated(api, status):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host, status=status)
    if status == "failed":
        call.failure_reason = "no_answer"  # Missed calls are represented this way.
    db.commit()
    response = submit(client, caller, call.id, rating=5)
    assert response.status_code == 409
    assert db.scalar(select(HostRating.id).where(HostRating.call_id == call.id)) is None


@pytest.mark.parametrize("scenario", ["unconnected", "missing_end", "future_end", "end_before_connection"])
def test_only_genuinely_connected_ended_calls_are_eligible(api, scenario):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host, connected=scenario != "unconnected")
    if scenario == "missing_end":
        call.ended_at = None
    elif scenario == "future_end":
        call.ended_at = datetime.now(timezone.utc) + timedelta(minutes=1)
    elif scenario == "end_before_connection":
        call.ended_at = call.connected_at - timedelta(seconds=1)
    db.commit()
    assert submit(client, caller, call.id, rating=5).status_code == 409


@pytest.mark.parametrize("actor", ["host", "stranger"])
def test_host_and_other_users_cannot_rate_call(api, actor):
    client, db, caller, host_user, stranger, host = api
    call = make_call(db, caller, host)
    db.commit()
    assert submit(client, host_user if actor == "host" else stranger, call.id, rating=5).status_code == 403
    assert db.scalar(select(HostRating.id).where(HostRating.call_id == call.id)) is None


@pytest.mark.parametrize("credential", ["missing", "invalid", "expired", "unknown", "inactive", "refresh"])
def test_submissions_require_valid_access_jwt(api, credential):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host)
    token = "invalid"
    if credential == "expired":
        payload = jwt.decode(security.create_access_token(caller.id), options={"verify_signature": False})
        payload["iat"] = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
        payload["exp"] = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp())
        token = jwt.encode(payload, security.JWT_SECRET_KEY, algorithm=security.JWT_ALGORITHM)
    elif credential == "unknown":
        token = security.create_access_token(uuid4())
    elif credential == "inactive":
        caller.is_active = False
        token = security.create_access_token(caller.id)
    elif credential == "refresh":
        token = security.create_refresh_token(caller.id)
    db.commit()
    headers = {} if credential == "missing" else {"Authorization": f"Bearer {token}"}
    response = client.post(f"/api/v1/calls/{call.id}/rating", headers=headers, json={"rating": 5})
    assert response.status_code == (403 if credential == "inactive" else 401)


@pytest.mark.parametrize(("value", "expected"), [("missing", 404), ("malformed", 422)])
def test_unknown_and_malformed_call_ids(api, value, expected):
    client, _, caller, _, _, _ = api
    call_id = uuid4() if value == "missing" else "not-a-uuid"
    assert submit(client, caller, call_id, rating=5).status_code == expected


def test_duplicate_submission_preserves_original_rating(api):
    client, db, caller, _, _, host = api
    call = make_call(db, caller, host)
    db.commit()
    assert submit(client, caller, call.id, rating=5, review="Original").status_code == 201
    assert submit(client, caller, call.id, rating=1, review="Replacement").status_code == 409
    rows = db.scalars(select(HostRating).where(HostRating.call_id == call.id)).all()
    assert len(rows) == 1
    assert (rows[0].rating, rows[0].review) == (5, "Original")


def test_summary_aggregates_all_stars_and_paginates_recent_reviews_privately(api):
    client, db, caller, _, stranger, host = api
    timestamp = datetime.now(timezone.utc)
    expected = []
    for index, stars in enumerate([5, 5, 4, 3, 2, 1]):
        call = make_call(db, caller, host)
        row = HostRating(call_id=call.id, user_id=caller.id, host_id=host.id, rating=stars,
                         review=f"Review {index}" if index else None, created_at=timestamp - timedelta(seconds=index))
        db.add(row)
        expected.append(row)
    # Another host's rating must not affect this host's metrics or reviews.
    other_host = Host(user_id=stranger.id, audio_enabled=True)
    db.add(other_host)
    db.flush()
    other_call = make_call(db, caller, other_host)
    db.add(HostRating(call_id=other_call.id, user_id=caller.id, host_id=other_host.id, rating=1, review="Other host"))
    db.commit()
    response = client.get(f"/api/v1/hosts/{host.id}/ratings?page=1&limit=2")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["host_id"] == str(host.id)
    assert data["average_rating"] == 3.33 and data["total_ratings"] == 6
    assert data["rating_distribution"] == {"1": 1, "2": 1, "3": 1, "4": 1, "5": 2}
    assert (data["page"], data["limit"], data["total_pages"]) == (1, 2, 3)
    assert [review["review"] for review in data["reviews"]] == [None, "Review 1"]
    assert all(set(review) == {"rating", "review", "created_at"} for review in data["reviews"])
    assert caller.email not in response.text and "Private User" not in response.text
    page2 = client.get(f"/api/v1/hosts/{host.id}/ratings?page=2&limit=2").json()["data"]
    assert [review["review"] for review in page2["reviews"]] == ["Review 2", "Review 3"]
    assert page2["total_ratings"] == 6 and page2["average_rating"] == 3.33
    beyond = client.get(f"/api/v1/hosts/{host.id}/ratings?page=10&limit=2").json()["data"]
    assert beyond["reviews"] == [] and beyond["total_ratings"] == 6


def test_empty_summary_and_profiles_report_zero(api):
    client, _, _, host_user, _, host = api
    summary = client.get(f"/api/v1/hosts/{host.id}/ratings").json()["data"]
    assert summary["average_rating"] == 0.0 and summary["total_ratings"] == 0
    assert summary["reviews"] == [] and summary["total_pages"] == 0
    assert summary["rating_distribution"] == {str(stars): 0 for stars in range(1, 6)}
    for path, headers in [(f"/api/v1/hosts/{host.id}", {}), ("/api/v1/hosts/me", auth(host_user))]:
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.json()["average_rating"] == 0.0 and response.json()["total_ratings"] == 0


def test_submitted_rating_updates_host_profiles_and_discovery(api):
    client, db, caller, host_user, _, host = api
    call = make_call(db, caller, host)
    db.commit()
    assert submit(client, caller, call.id, rating=4).status_code == 201
    for path, headers in [(f"/api/v1/hosts/{host.id}", {}), ("/api/v1/hosts/me", auth(host_user))]:
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.json()["average_rating"] == 4.0 and response.json()["total_ratings"] == 1
    class AvailablePresence:
        async def get_host_availability(self, ids):
            return {host_id: "available" for host_id in ids}
    app.dependency_overrides[get_presence_service] = lambda: AvailablePresence()
    response = client.get("/api/v1/hosts/available")
    assert response.status_code == 200, response.text
    item = next(item for item in response.json() if item["id"] == str(host.id))
    assert item["average_rating"] == 4.0 and item["total_ratings"] == 1


@pytest.mark.parametrize("query", ["page=0", "limit=0", "limit=101", "page=abc"])
def test_summary_rejects_invalid_pagination(api, query):
    client, _, _, _, _, host = api
    assert client.get(f"/api/v1/hosts/{host.id}/ratings?{query}").status_code == 422


@pytest.mark.parametrize(("value", "expected"), [("missing", 404), ("malformed", 422)])
def test_summary_rejects_missing_and_malformed_hosts(api, value, expected):
    client, *_ = api
    host_id = uuid4() if value == "missing" else "not-a-uuid"
    assert client.get(f"/api/v1/hosts/{host_id}/ratings").status_code == expected


def test_storage_failure_returns_generic_error_and_no_rating(api, monkeypatch):
    client, db, caller, _, _, host = api
    from app.api.routes import calls
    call = make_call(db, caller, host)
    db.commit()
    def fail(*args):
        raise SQLAlchemyError("sensitive details")
    monkeypatch.setattr(calls, "submit_host_rating", fail)
    response = submit(client, caller, call.id, rating=5)
    assert response.status_code == 503
    assert "sensitive" not in response.text
    assert db.scalar(select(HostRating.id).where(HostRating.call_id == call.id)) is None


def test_concurrent_submissions_create_exactly_one_rating(pg_engine):
    # Separate committed connections exercise real row locking. The disposable
    # database runner removes this data after the suite.
    with Session(pg_engine) as db:
        caller, _, _, host = make_users_and_host(db)
        call = make_call(db, caller, host)
        caller_id, call_id = caller.id, call.id
        db.commit()
    previous = app.dependency_overrides.copy()
    def sessions():
        with Session(pg_engine) as db:
            yield db
    app.dependency_overrides[get_db] = sessions
    headers = {"Authorization": f"Bearer {security.create_access_token(caller_id)}"}
    try:
        def attempt(stars):
            client = TestClient(app)
            try:
                return client.post(f"/api/v1/calls/{call_id}/rating", headers=headers, json={"rating": stars}).status_code
            finally:
                client.close()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, [4, 5]))
        assert sorted(results) == [201, 409]
        with Session(pg_engine) as db:
            assert db.scalar(select(func.count()).select_from(HostRating).where(HostRating.call_id == call_id)) == 1
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


# ============================================================
# Account deletion - public host visibility
# ============================================================

@pytest.mark.parametrize(
    "state",
    ["pending", "expired", "deleted"],
)
@pytest.mark.parametrize(
    "suffix",
    ["", "/ratings"],
)
def test_account_deletion_hides_public_host(api, state, suffix):
    client, db, _, host_user, _, host = api

    now = datetime.now(timezone.utc)
    host_id = host.id

    host_user.is_deletion_requested = True
    host_user.deletion_requested_at = now - timedelta(days=1)
    host_user.scheduled_deletion_at = now + timedelta(days=29)
    host_user.deletion_reason = "privacy_concern"

    if state in ("expired", "deleted"):
        host_user.deletion_requested_at = now - timedelta(days=31)
        host_user.scheduled_deletion_at = now - timedelta(days=1)

    if state == "deleted":
        host_user.is_active = False
        host_user.is_deletion_requested = False
        host_user.deleted_at = now

    db.commit()

    response = client.get(
        f"/api/v1/hosts/{host_id}{suffix}"
    )

    assert response.status_code == 404, response.text

    db.expire_all()

    stored_host = db.get(Host, host_id)

    assert stored_host is not None
    assert stored_host.is_active is True


@pytest.mark.parametrize("suffix", ["", "/ratings"])
def test_recovered_host_is_publicly_visible(api, suffix):
    client, db, _, host_user, _, host = api

    now = datetime.now(timezone.utc)
    host_id = host.id

    host_user.is_deletion_requested = True
    host_user.deletion_requested_at = now
    host_user.scheduled_deletion_at = now + timedelta(days=30)
    host_user.deletion_reason = "privacy_concern"

    db.commit()

    path = f"/api/v1/hosts/{host_id}{suffix}"

    assert client.get(path).status_code == 404

    host_user.is_deletion_requested = False
    host_user.deletion_requested_at = None
    host_user.scheduled_deletion_at = None
    host_user.deletion_reason = None
    host_user.deletion_feedback = None

    db.commit()

    response = client.get(path)

    assert response.status_code == 200, response.text


def test_account_deletion_preserves_existing_ratings(api):
    client, db, caller, host_user, _, host = api

    call = make_call(db, caller, host)
    db.commit()

    response = submit(
        client,
        caller,
        call.id,
        rating=5,
        review="Original review",
    )

    assert response.status_code == 201

    rating_id = UUID(response.json()["data"]["id"])
    host_id = host.id
    now = datetime.now(timezone.utc)

    host_user.is_deletion_requested = False
    host_user.is_active = False
    host_user.deletion_requested_at = now - timedelta(days=31)
    host_user.scheduled_deletion_at = now - timedelta(days=1)
    host_user.deletion_reason = "privacy_concern"
    host_user.deleted_at = now

    db.commit()

    assert client.get(
        f"/api/v1/hosts/{host_id}/ratings"
    ).status_code == 404

    db.expire_all()

    stored_rating = db.get(HostRating, rating_id)

    assert stored_rating is not None
    assert stored_rating.host_id == host_id
    assert stored_rating.rating == 5
    assert stored_rating.review == "Original review"

    assert db.get(Host, host_id) is not None


@pytest.mark.parametrize(
    "state",
    ["inactive_host", "inactive_user", "suspended_user"],
)
@pytest.mark.parametrize("suffix", ["", "/ratings"])
def test_existing_public_visibility_policy_preserved(api, state, suffix):
    client, db, _, host_user, _, host = api

    if state == "inactive_host":
        host.is_active = False
    elif state == "inactive_user":
        host_user.is_active = False
    else:
        host_user.suspended_until = (
            datetime.now(timezone.utc) + timedelta(hours=1)
        )

    db.commit()

    response = client.get(
        f"/api/v1/hosts/{host.id}{suffix}"
    )

    assert response.status_code == 200, response.text


def test_available_hosts_can_list_every_connected_host_with_its_state(api):
    client, db, caller, host_user, _, host = api

    class InCallPresence:
        async def get_host_availability(self, ids):
            return {host_id: "in_call" for host_id in ids}

    app.dependency_overrides[get_presence_service] = lambda: InCallPresence()

    default = client.get("/api/v1/hosts/available")
    assert default.status_code == 200, default.text
    assert all(item["id"] != str(host.id) for item in default.json())

    response = client.get("/api/v1/hosts/available?include_unavailable=true")
    assert response.status_code == 200, response.text
    item = next(item for item in response.json() if item["id"] == str(host.id))
    assert item["availability"] == "in_call"
    assert item["presence"] == {"status": "busy", "accepting_calls": True, "current_call_id": None}
    assert response.headers["X-Available-Count"] == "0"
    assert int(response.headers["X-Total-Count"]) >= 1
