"""Admin host earnings: /api/v1/admin/host-earnings, against PostgreSQL.

Reuses the payout fixtures: needs CALLS_TEST_DATABASE_URL pointing to a migrated
disposable *_test database. No Cashfree call is made.
"""

from uuid import uuid4

from app.core.admin_dependencies import get_current_admin
from app.main import app
from app.models.admin_user import AdminUser
from tests.test_host_payouts import env, pg_engine, request  # noqa: F401  (pytest fixtures)

BASE = "/api/v1/admin/host-earnings"


def test_list_shows_each_balance_and_totals(env):
    env["earn"](600)
    env["earn"](100, matured=False)
    assert request(env, amount_inr="500.00").status_code == 201

    response = env["api"].get(BASE, params={"search": env["host_user"].email})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["pagination"]["total"] == 1
    row = data["items"][0]
    assert row["user_id"] == str(env["host_user"].id)
    assert row["total_earned"]["paise"] == 70000
    assert row["on_hold"]["paise"] == 10000
    assert row["in_payout"]["paise"] == 50000
    assert row["available"]["paise"] == 10000
    assert row["withdrawn"]["paise"] == 0
    assert row["available"]["inr"] == "100.00"
    assert data["totals"]["hosts"] == 1
    assert data["totals"]["total_earned"]["paise"] == 70000


def test_list_includes_hosts_without_earnings_and_sorts(env):
    response = env["api"].get(BASE, params={"search": env["host_user"].email, "sort": "total_earned"})
    assert response.status_code == 200
    row = response.json()["data"]["items"][0]
    assert row["total_earned"]["paise"] == 0 and row["last_earned_at"] is None
    assert env["api"].get(BASE, params={"sort": "nonsense"}).status_code == 422


def test_detail_matches_the_hosts_own_overview(env):
    env["earn"](600)
    assert request(env, amount_inr="500.00").status_code == 201
    response = env["api"].get(f"{BASE}/{env['host_user'].id}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total_earned_paise"] == 60000
    assert data["available_paise"] == 10000
    assert data["in_payout_paise"] == 50000
    assert data["kyc_status"] == "VERIFIED"
    assert data["blocked_reason"] == "PAYOUT_IN_PROGRESS"
    assert data["open_payout"]["status"] == "PENDING_APPROVAL"
    assert data["email"] == env["host_user"].email


def test_entries_are_newest_first_with_state(env):
    env["earn"](600)
    env["earn"](100, matured=False)
    response = env["api"].get(f"{BASE}/{env['host_user'].id}/entries", params={"page_size": 10})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pagination"]["total"] == 2
    assert [e["state"] for e in body["data"]] == ["on_hold", "available"]
    assert body["data"][0]["amount_inr"] == "100.00"


def test_non_host_is_404(env):
    assert env["api"].get(f"{BASE}/{env['plain'].id}").status_code == 404
    assert env["api"].get(f"{BASE}/{env['plain'].id}/entries").status_code == 404
    assert env["api"].get(f"{BASE}/{uuid4()}").status_code == 404


def test_requires_payouts_read(env):
    support = AdminUser(email=f"support-{uuid4().hex}@example.test", hashed_password="x", name="Support", role="support")
    env["db"].add(support)
    env["db"].commit()
    app.dependency_overrides[get_current_admin] = lambda: support
    assert env["api"].get(BASE).status_code == 403
    assert env["api"].get(f"{BASE}/{env['host_user'].id}").status_code == 403
    assert env["api"].get(f"{BASE}/{env['host_user'].id}/entries").status_code == 403
