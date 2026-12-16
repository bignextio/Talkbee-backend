"""Account deletion: emailed code from the website, and in-app deletion."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.routes import account_deletion as routes
from app.core import security
from app.core.database import Base, get_db
from app.main import app
from app.models import Call, Host, User
from app.models.host_rating import HostRating
from app.models.account_deletion import AccountDeletionEvent, AccountDeletionOtp, AccountDeletionRateHit
from app.models.refresh_token import RefreshToken
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services import account_deletion_service as service

SENT: list[tuple[str, str, str]] = []


@pytest.fixture()
def api(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[
        User.__table__, Host.__table__, Call.__table__, HostRating.__table__, Wallet.__table__, WalletTransaction.__table__, RefreshToken.__table__,
        AccountDeletionOtp.__table__, AccountDeletionEvent.__table__, AccountDeletionRateHit.__table__,
    ])
    db = Session(bind=engine, expire_on_commit=False)
    user = User(id=uuid4(), google_id="g-1", email="asha@gmail.com", name="Asha", is_active=True)
    other = User(id=uuid4(), google_id="g-2", email="ravi@gmail.com", name="Ravi", is_active=True)
    db.add_all([user, other])
    db.flush()
    db.add(Host(id=uuid4(), user_id=user.id, display_name="Asha", is_active=True))
    db.add(Wallet(id=uuid4(), user_id=user.id, balance_coins=250))
    db.add(RefreshToken(id=uuid4(), user_id=user.id, token_hash="h1",
                        expires_at=datetime.now(timezone.utc) + timedelta(days=7)))
    db.commit()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    SENT.clear()
    monkeypatch.setattr(routes, "send_email",
                        lambda to, subject, text, html=None, category="": SENT.append((to, subject, text)) or True)
    client = TestClient(app, client=("203.0.113.5", 5000))
    try:
        yield client, db, user, other
    finally:
        client.close()
        db.close()
        engine.dispose()


def code() -> str:
    return SENT[-1][2].split("deletion code is ")[1][:6]


def ask(client, email, ip="203.0.113.5"):
    return client.post("/api/v1/account-deletion/request", json={"email": email},
                       headers={"X-Forwarded-For": ip})


def confirm(client, email, otp):
    return client.post("/api/v1/account-deletion/confirm", json={"email": email, "otp": otp})


def test_same_answer_for_known_and_unknown_email(api):
    client, *_ = api
    known, unknown = ask(client, "Asha@Gmail.com "), ask(client, "nobody@gmail.com")
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"status": "sent_if_exists", "resend_after": 60}
    assert [to for to, *_ in SENT] == ["asha@gmail.com"]


def test_invalid_email_is_rejected(api):
    client, *_ = api
    assert ask(client, "not-an-email").status_code == 422


def test_resend_within_gap_sends_nothing(api):
    client, *_ = api
    ask(client, "asha@gmail.com")
    again = ask(client, "asha@gmail.com")
    assert again.status_code == 202 and again.json()["resend_after"] <= 60
    assert len(SENT) == 1


def test_ip_rate_limit(api):
    client, *_ = api
    for i in range(10):
        assert ask(client, f"user{i}@gmail.com").status_code == 202
    limited = ask(client, "another@gmail.com")
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0


def test_wrong_codes_then_locked(api):
    client, *_ = api
    ask(client, "asha@gmail.com")
    right = code()
    wrong = "000000" if right != "000000" else "111111"
    for left in (4, 3, 2, 1, 0):
        response = confirm(client, "asha@gmail.com", wrong)
        assert response.status_code == 400 and response.json()["attempts_left"] == left
    assert confirm(client, "asha@gmail.com", right).status_code == 400


def test_expired_code(api):
    client, db, *_ = api
    ask(client, "asha@gmail.com")
    otp = db.scalar(select(AccountDeletionOtp))
    otp.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert confirm(client, "asha@gmail.com", code()).status_code == 400


def test_delete_deactivates_and_keeps_records(api):
    client, db, user, other = api
    ask(client, "asha@gmail.com")
    response = confirm(client, "asha@gmail.com", code())
    assert response.status_code == 200 and response.json() == {"success": True, "status": "deleted"}
    assert SENT[-1][1] == "Your EmoTalker account has been deleted"

    db.expire_all()
    deleted = db.get(User, user.id)
    assert deleted.is_active is False and deleted.deleted_at is not None
    assert deleted.deletion_source == "web_otp" and deleted.email == "asha@gmail.com"
    assert deleted.purge_after is not None
    assert db.scalar(select(Host).where(Host.user_id == user.id)).is_active is False
    assert db.scalar(select(RefreshToken).where(RefreshToken.user_id == user.id)).revoked_at is not None
    assert db.scalar(select(Wallet).where(Wallet.user_id == user.id)).balance_coins == 0
    ledger = db.scalar(select(WalletTransaction).where(WalletTransaction.user_id == user.id))
    assert ledger.transaction_type == "debit" and ledger.amount_coins == 250
    assert db.scalar(select(AccountDeletionEvent).where(AccountDeletionEvent.event == "deleted")).source == "web_otp"
    assert db.get(User, other.id).is_active is True

    # A deleted account can't sign in or ask again; the answer stays the same.
    sent = len(SENT)
    assert ask(client, "asha@gmail.com", ip="198.51.100.7").status_code == 202 and len(SENT) == sent
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {security.create_access_token(user.id)}"})
    assert me.status_code == 403


def test_in_app_delete(api):
    client, db, user, _ = api
    response = client.delete("/api/v1/account",
                             headers={"Authorization": f"Bearer {security.create_access_token(user.id)}"})
    assert response.status_code == 200 and response.json()["status"] == "deleted"
    db.expire_all()
    assert db.get(User, user.id).deletion_source == "in_app"


def test_purge_respects_retention_and_legal_hold(api):
    _, db, user, other = api
    past = datetime.now(timezone.utc) - timedelta(days=1)
    for u in (user, other):
        u.is_active, u.deleted_at, u.purge_after = False, past, past
    other.legal_hold = True
    db.commit()
    assert service.purge_expired_accounts(db) == 1
    assert user.email.startswith("deleted+") and user.google_id is None and user.name is None
    assert other.email == "ravi@gmail.com"
    assert service.purge_expired_accounts(db) == 0


def test_client_ip_trusts_only_proxies():
    assert service.client_ip("10.0.1.2", "1.2.3.4, 10.0.1.2") == "1.2.3.4"
    assert service.client_ip("8.8.8.8", "1.2.3.4") == "8.8.8.8"
