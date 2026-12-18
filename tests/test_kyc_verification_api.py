"""PAN, DigiLocker, UPI and KYC status API tests against PostgreSQL.

Cashfree is replaced by httpx.MockTransport: no real (paid) request is made.
Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Host, User
from app.models.kyc_verification import PanDocument, PanVerification, UpiVerification
from app.services import kyc_verification_service as kyc
from app.services.cashfree_client import CashfreeClient, get_cashfree_client
from app.services.kyc_crypto import KycCrypto

SECRET = "cf-api-test-secret"
PAN = "ABCDE1234F"


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if not {"pan_verifications", "upi_verifications"}.issubset(inspect(engine).get_table_names()):
        pytest.skip("KYC tables are not migrated in the test database")
    yield engine
    engine.dispose()


class FakeRedis:
    def __init__(self):
        self.allowed = True
        self.calls = 0

    async def eval(self, script, numkeys, key, max_requests, window):
        self.calls += 1
        return (1, window) if self.allowed else (0, 120)


class Cashfree:
    """Records every request; responses are queued per path."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.responses: dict[str, list] = {}

    def queue(self, path: str, *responses):
        self.responses.setdefault(path, []).extend(responses)

    def handler(self, request: httpx.Request):
        self.requests.append(request)
        path = request.url.path.removeprefix("/verification")
        item = self.responses[path].pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx.Response):
            return item
        status, body = item
        return httpx.Response(status, json=body)

    def paid(self, path: str) -> int:
        return sum(1 for r in self.requests if r.url.path == "/verification" + path)


@pytest.fixture
def env(pg_engine, monkeypatch):
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_ID", "cf-id")
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", SecretStr(SECRET))
    monkeypatch.setattr(settings, "KYC_ENCRYPTION_KEY", SecretStr("cd" * 32))
    monkeypatch.setattr(settings, "CASHFREE_ENV", "sandbox")

    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        users = {}

        def make_user(label, *, host=True):
            user = User(email=f"kyc-{label}-{uuid4().hex}@example.test")
            db.add(user)
            db.flush()
            if host:
                # An inactive host profile is enough: payouts need verification first.
                db.add(Host(user_id=user.id))
            db.commit()
            users[label] = user
            return user

        alice, bob = make_user("alice"), make_user("bob")
        carol = make_user("carol", host=False)
        cashfree = Cashfree()
        redis = FakeRedis()
        state = {"user": alice}
        client = CashfreeClient(settings, transport=httpx.MockTransport(cashfree.handler))

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: state["user"]
        app.dependency_overrides[get_cashfree_client] = lambda: client
        previous_redis = getattr(app.state, "redis", None)
        app.state.redis = redis
        try:
            yield {
                "api": TestClient(app),
                "db": db,
                "cf": cashfree,
                "redis": redis,
                "alice": alice,
                "bob": bob,
                "carol": carol,
                "as_user": lambda user: state.__setitem__("user", user),
            }
        finally:
            app.dependency_overrides.clear()
            app.state.redis = previous_redis
            db.close()
            outer.rollback()


def pan_ok(name="JOHN SNOW", **extra):
    body = {
        "pan": PAN, "type": "Individual", "reference_id": 161, "name_provided": "JOHN SNOW",
        "registered_name": name, "valid": True, "message": "PAN verified successfully",
        "name_match_score": "100.00", "name_match_result": "DIRECT_MATCH",
        "aadhaar_seeding_status": "Y", "aadhaar_seeding_status_desc": "Aadhaar is linked to PAN",
        "last_updated_at": "01/01/2019", "name_pan_card": name, "pan_status": "VALID",
        "pan_status_code": "E", "pan_status_desc": "Existing and Valid",
    }
    body.update(extra)
    return 200, body


def upi_ok(status="VALID", name="JOHN SNOW", **extra):
    body = {
        "verification_id": "ignored", "reference_id": 4321, "status": status, "vpa": "john@okaxis",
        "ifsc": "UTIB0000001", "name_at_bank": name, "utr": "123456789012", "bank_account": "917010012345678",
        "name_match_score": "100", "name_match_result": "MATCH",
        "ifsc_details": {"bank": "Axis Bank", "branch": "MG Road", "city": "Bengaluru", "state": "Karnataka",
                         "category": "commercial", "upi": "true", "micr": 560211002},
    }
    body.update(extra)
    return 200, body


PAN_BODY = {"pan": "abcde1234f", "customer_name": "John Snow", "consent": True}
UPI_BODY = {"vpa": "John@OkAxis", "customer_name": "John Snow", "consent": True}


# ------------------------------------------------------------------ hosts only


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/v1/verification/pan", PAN_BODY),
    ("post", "/api/v1/verification/pan/digilocker", {"consent": True}),
    ("get", "/api/v1/verification/pan/digilocker/dgl_x/status", None),
    ("get", "/api/v1/verification/pan/digilocker/dgl_x/document", None),
    ("post", "/api/v1/verification/upi", UPI_BODY),
    ("get", "/api/v1/verification/upi/history", None),
    ("get", "/api/v1/verification/upi/upi_x", None),
    ("get", "/api/v1/verification/kyc/status", None),
])
def test_normal_users_cannot_use_verification(env, method, path, body):
    env["as_user"](env["carol"])
    kwargs = {"json": body} if body is not None else {}
    response = getattr(env["api"], method)(path, **kwargs)
    assert response.status_code == 403
    assert response.json()["detail"] == "Only hosts can verify PAN and UPI for payouts."
    assert env["cf"].requests == []
    assert env["redis"].calls == 0


# ------------------------------------------------------------------ PAN


def test_pan_verified_exact_match_masked_and_encrypted(env):
    env["cf"].queue("/pan", pan_ok())
    response = env["api"].post("/api/v1/verification/pan", json=PAN_BODY)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "VERIFIED"
    assert data["masked_pan"] == "XXXXXX234F"
    assert data["name_match"]["match_result"] == "EXACT_MATCH"
    assert data["provider_name_match"] == {"score": "100.00", "result": "DIRECT_MATCH"}
    assert data["aadhaar_linked"] is True
    assert PAN not in response.text

    sent = env["cf"].requests[0]
    assert sent.headers["x-client-secret"] == SECRET
    assert sent.read() == b'{"pan":"ABCDE1234F","name":"John Snow"}'

    record = env["db"].scalar(select(PanVerification).where(PanVerification.verification_id == data["verification_id"]))
    assert record.consent_given and record.consent_timestamp is not None
    assert PAN.encode() not in record.pan_encrypted
    assert KycCrypto().decrypt(record.pan_encrypted, context="pan") == PAN
    assert "pan" not in record.provider_response and "registered_name" not in record.provider_response


def test_invalid_pan_response(env):
    env["cf"].queue("/pan", (200, {"pan": PAN, "reference_id": 1, "valid": False, "message": "Invalid PAN",
                                   "name_match_score": 0, "name_match_result": "-", "pan_status_code": "N"}))
    data = env["api"].post("/api/v1/verification/pan", json=PAN_BODY).json()["data"]
    assert data["status"] == "INVALID"
    assert data["name_match"]["match_result"] == "UNAVAILABLE"
    assert data["provider_name_match"]["result"] is None


@pytest.mark.parametrize("registered,expected", [("JOHN STARK", "PARTIAL_MATCH"), ("ARYA STARK", "NO_MATCH")])
def test_pan_name_partial_and_mismatch(env, registered, expected):
    env["cf"].queue("/pan", pan_ok(name=registered))
    data = env["api"].post("/api/v1/verification/pan", json=PAN_BODY).json()["data"]
    assert data["status"] == "VERIFIED"
    assert data["name_match"]["match_result"] == expected


@pytest.mark.parametrize("body", [
    {**PAN_BODY, "consent": False},
    {"pan": PAN, "customer_name": "John Snow"},
])
def test_pan_requires_consent(env, body):
    response = env["api"].post("/api/v1/verification/pan", json=body)
    assert response.status_code == 422
    assert env["cf"].requests == []
    assert env["redis"].calls == 0


def test_pan_invalid_format_never_reaches_provider(env):
    response = env["api"].post("/api/v1/verification/pan", json={**PAN_BODY, "pan": "ABCD1234F"})
    assert response.status_code == 422
    assert env["cf"].requests == []


def test_pan_duplicate_reuses_result_without_paying(env):
    env["cf"].queue("/pan", pan_ok())
    first = env["api"].post("/api/v1/verification/pan", json=PAN_BODY).json()["data"]
    second = env["api"].post("/api/v1/verification/pan", json=PAN_BODY).json()["data"]
    assert second["reused"] is True
    assert second["verification_id"] == first["verification_id"]
    assert env["cf"].paid("/pan") == 1


def test_pan_verified_by_another_user_is_refused_before_paying(env):
    env["cf"].queue("/pan", pan_ok())
    assert env["api"].post("/api/v1/verification/pan", json=PAN_BODY).status_code == 200
    env["as_user"](env["bob"])
    response = env["api"].post("/api/v1/verification/pan", json=PAN_BODY)
    assert response.status_code == 409
    assert env["cf"].paid("/pan") == 1


def test_pan_unknown_provider_status_is_not_success(env):
    env["cf"].queue("/pan", (200, {"pan": PAN, "valid": None, "pan_status": "UNDER_REVIEW"}))
    data = env["api"].post("/api/v1/verification/pan", json=PAN_BODY).json()["data"]
    assert data["status"] == "FAILED"
    assert data["error_code"] == "unknown_provider_status"


def test_pan_invalid_credentials(env):
    env["cf"].queue("/pan", (401, {"type": "authentication_error", "code": "authentication_failed",
                                   "message": "Invalid clientId and clientSecret combination"}))
    response = env["api"].post("/api/v1/verification/pan", json=PAN_BODY)
    assert response.status_code == 503
    assert SECRET not in response.text
    record = env["db"].scalar(select(PanVerification).where(PanVerification.user_id == env["alice"].id))
    assert (record.verification_status, record.error_code) == ("FAILED", "authentication_failed")


def test_rate_limited_before_paying(env):
    env["redis"].allowed = False
    response = env["api"].post("/api/v1/verification/pan", json=PAN_BODY)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "120"
    assert env["cf"].requests == []


# ------------------------------------------------------------------ DigiLocker


def start_digilocker(env):
    env["cf"].queue("/digilocker", (200, {
        "verification_id": "x", "reference_id": 12345, "status": "PENDING",
        "url": "https://verification-test.cashfree.com/dgl/h7562ci7us0", "document_requested": ["PAN"],
    }))
    response = env["api"].post("/api/v1/verification/pan/digilocker", json={"consent": True, "customer_name": "John Snow"})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_digilocker_url_generation(env):
    data = start_digilocker(env)
    assert data["authorization_url"] == "https://verification-test.cashfree.com/dgl/h7562ci7us0"
    assert data["status"] == "PENDING"
    body = env["cf"].requests[0].read()
    assert b'"document_requested":["PAN"]' in body
    assert data["verification_id"].encode() in body


def test_digilocker_requires_consent(env):
    response = env["api"].post("/api/v1/verification/pan/digilocker", json={"consent": False})
    assert response.status_code == 422
    assert env["cf"].requests == []


def test_digilocker_pending_status(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker", (200, {"status": "PENDING", "verification_id": session["verification_id"],
                                          "document_consent": None}))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/status")
    assert response.json()["data"]["status"] == "PENDING"
    assert env["cf"].requests[-1].url.params["verification_id"] == session["verification_id"]


def test_digilocker_consent_denied(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker", (200, {"status": "CONSENT_DENIED", "document_consent": None}))
    data = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/status").json()["data"]
    assert data["status"] == "CANCELLED"
    assert data["authorization_url"] is None
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.status_code == 409


PDF = b"%PDF-1.7\n" + b"PAN ABCDE1234F JOHN SNOW " * 40 + b"\n%%EOF"


def digilocker_document_ok(session, **extra):
    body = {
        "reference_id": 408, "verification_id": session["verification_id"], "status": "SUCCESS", "pan": PAN,
        "type": "Individual", "dob": "02-02-1995", "name_pan_card": "JOHN SNOW", "gender": "Male",
        "xml_file": "https://files.example/x.xml", "pdf_file": "https://files.example/x.pdf",
    }
    body.update(extra)
    return 200, body


def pan_document(env, session):
    return env["db"].scalar(
        select(PanDocument).join(PanVerification, PanVerification.id == PanDocument.pan_verification_id)
        .where(PanVerification.verification_id == session["verification_id"])
    )


def test_digilocker_document_verifies_pan_without_keeping_files(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(session))
    env["cf"].queue("/x.pdf", httpx.Response(200, content=PDF, headers={"Content-Type": "application/pdf"}))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    data = response.json()["data"]
    assert data["status"] == "VERIFIED" and data["masked_pan"] == "XXXXXX234F"
    assert data["name_match"]["match_result"] == "EXACT_MATCH"
    for leaked in (PAN, "x.xml", "x.pdf", "02-02-1995"):
        assert leaked not in response.text
    record = env["db"].scalar(select(PanVerification).where(PanVerification.verification_id == session["verification_id"]))
    assert "xml_file" not in record.provider_response and "dob" not in record.provider_response


def test_digilocker_pan_pdf_is_stored_encrypted(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(session))
    env["cf"].queue("/x.pdf", httpx.Response(200, content=PDF))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.status_code == 200 and response.json()["data"]["status"] == "VERIFIED"

    document_call = next(r for r in env["cf"].requests if r.url.path == "/verification/digilocker/document/PAN")
    assert document_call.url.params["include_pdf"] == "true"
    file_call = next(r for r in env["cf"].requests if r.url.path == "/x.pdf")
    # The file host never sees the Cashfree credentials.
    assert "x-client-secret" not in file_call.headers and "x-client-id" not in file_call.headers

    document = pan_document(env, session)
    assert document is not None and document.user_id == env["alice"].id
    assert document.size_bytes == len(PDF) and document.content_type == "application/pdf"
    assert PDF not in document.content_encrypted and b"ABCDE1234F" not in document.content_encrypted
    stored = kyc.get_latest_pan_document(env["db"], user_id=env["alice"].id)
    assert stored.content == PDF and stored.masked_pan == "XXXXXX234F"


@pytest.mark.parametrize("file_response", [
    httpx.Response(404, json={"message": "expired"}),
    httpx.Response(200, content=b"<html>not a pdf</html>"),
    httpx.Response(200, content=b"%PDF-" + b"x" * 4096),
    httpx.ConnectError("down"),
])
def test_pan_pdf_failures_still_verify(env, monkeypatch, file_response):
    monkeypatch.setattr(settings, "KYC_PAN_PDF_MAX_BYTES", 2048)
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(session))
    env["cf"].queue("/x.pdf", file_response)
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.status_code == 200 and response.json()["data"]["status"] == "VERIFIED"
    assert pan_document(env, session) is None


@pytest.mark.parametrize("url", [
    None,
    "http://files.example/x.pdf",
    "https://127.0.0.1/x.pdf",
    "https://10.0.0.5/x.pdf",
    "https://localhost/x.pdf",
    "https://user:pass@files.example/x.pdf",
])
def test_missing_or_unsafe_pdf_link_is_not_fetched(env, url):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(session, pdf_file=url))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.json()["data"]["status"] == "VERIFIED"
    assert [r for r in env["cf"].requests if r.url.path == "/x.pdf"] == []
    assert pan_document(env, session) is None


def test_pan_pdf_storage_can_be_turned_off(env, monkeypatch):
    monkeypatch.setattr(settings, "KYC_STORE_PAN_PDF", False)
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(session))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.json()["data"]["status"] == "VERIFIED"
    document_call = next(r for r in env["cf"].requests if r.url.path == "/verification/digilocker/document/PAN")
    assert document_call.url.params["include_pdf"] == "false"
    assert [r for r in env["cf"].requests if r.url.path == "/x.pdf"] == []
    assert pan_document(env, session) is None


def test_pan_pdf_not_kept_when_pan_is_linked_to_another_account(env):
    first = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(first))
    env["cf"].queue("/x.pdf", httpx.Response(200, content=PDF))
    env["api"].get(f"/api/v1/verification/pan/digilocker/{first['verification_id']}/document")

    env["as_user"](env["bob"])
    second = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", digilocker_document_ok(second))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{second['verification_id']}/document")
    assert response.status_code == 409
    assert pan_document(env, second) is None


def test_digilocker_document_pending(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", (202, {"type": "validation_pending", "code": "validation_pending"}))
    data = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document").json()["data"]
    assert data["status"] == "PENDING"


def test_digilocker_document_consent_not_granted(env):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", (400, {"type": "validation_error", "code": "consent_not_granted"}))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.status_code == 409
    record = env["db"].scalar(select(PanVerification).where(PanVerification.verification_id == session["verification_id"]))
    assert record.verification_status == "CANCELLED"


def test_unauthorized_document_access(env):
    session = start_digilocker(env)
    env["as_user"](env["bob"])
    for suffix in ("status", "document"):
        response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/{suffix}")
        assert response.status_code == 404
    assert env["cf"].paid("/digilocker") == 1  # only the create call


# ------------------------------------------------------------------ UPI


def test_upi_valid_exact_match(env):
    env["cf"].queue("/upi/penny-drop", upi_ok())
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    data = response.json()["data"]
    assert data["status"] == "VALID" and data["vpa"] == "john@okaxis"
    assert data["name_match"]["match_result"] == "EXACT_MATCH"
    assert data["masked_bank_account"] == "XXXXXXXXXXX5678"
    assert data["bank_name"] == "Axis Bank"
    assert "917010012345678" not in response.text

    import json
    sent = json.loads(env["cf"].requests[0].read())
    assert sent["vpa"] == "john@okaxis" and sent["name"] == "John Snow"
    assert sent["merchant_user_id"] == str(env["alice"].id)
    consent = sent["user_consent"]
    assert consent["obtained"] is True and consent["type"] == "EXPLICIT"
    stamp = datetime.strptime(consent["timestamp"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=5)

    record = env["db"].scalar(select(UpiVerification).where(UpiVerification.verification_id == data["verification_id"]))
    assert sent["verification_id"] == record.verification_id
    assert b"917010012345678" not in record.bank_account_encrypted
    assert "bank_account" not in record.provider_response


@pytest.mark.parametrize("status", ["INVALID", "ACCOUNT_BLOCKED"])
def test_upi_invalid_and_blocked(env, status):
    env["cf"].queue("/upi/penny-drop", upi_ok(status=status, name=None, ifsc=None, bank_account=None,
                                              utr=None, name_match_score=None, name_match_result=None,
                                              ifsc_details={"bank": None}))
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == status
    assert data["name_match"]["match_result"] == "UNAVAILABLE"


@pytest.mark.parametrize("bank_name,expected", [("JOHN STARK", "PARTIAL_MATCH"), ("ARYA STARK", "NO_MATCH")])
def test_upi_partial_and_mismatch(env, bank_name, expected):
    env["cf"].queue("/upi/penny-drop", upi_ok(name=bank_name))
    data = env["api"].post("/api/v1/verification/upi", json=UPI_BODY).json()["data"]
    assert data["status"] == "VALID"
    assert data["name_match"]["match_result"] == expected


def test_upi_missing_bank_details(env):
    env["cf"].queue("/upi/penny-drop", upi_ok(name=None, bank_account=None, ifsc=None, ifsc_details=None))
    data = env["api"].post("/api/v1/verification/upi", json=UPI_BODY).json()["data"]
    assert data["status"] == "VALID"
    assert data["name_match"]["match_result"] == "UNAVAILABLE"
    assert data["masked_bank_account"] is None and data["bank_name"] is None


def test_upi_requires_consent(env):
    response = env["api"].post("/api/v1/verification/upi", json={**UPI_BODY, "consent": False})
    assert response.status_code == 422
    assert env["cf"].requests == []


def test_upi_invalid_vpa(env):
    response = env["api"].post("/api/v1/verification/upi", json={**UPI_BODY, "vpa": "not a vpa"})
    assert response.status_code == 422
    assert env["cf"].requests == []


@pytest.mark.parametrize("status,body,expected", [
    (401, {"type": "authentication_error", "code": "authentication_failed"}, 503),
    (403, {"type": "authentication_error", "code": "ip_validation_failed",
           "message": "IP not whitelisted your current ip is 203.0.113.9"}, 503),
    (400, {"type": "validation_error", "code": "user_consent.timestamp_value_invalid",
           "message": "timestamp should be within 5 minutes"}, 503),
    (400, {"type": "validation_error", "code": "vpa_value_invalid"}, 422),
    (502, {"type": "internal_error", "code": "bank_gateway_error"}, 502),
])
def test_upi_provider_errors(env, status, body, expected):
    env["cf"].queue("/upi/penny-drop", (status, body))
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    assert response.status_code == expected
    assert "203.0.113.9" not in response.text and SECRET not in response.text
    record = env["db"].scalar(select(UpiVerification).where(UpiVerification.user_id == env["alice"].id))
    assert record.verification_status in ("FAILED", "INVALID")
    assert record.error_code == body["code"]


def test_upi_timeout_is_not_retried(env):
    env["cf"].queue("/upi/penny-drop", httpx.ReadTimeout("slow"))
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    assert response.status_code == 504
    assert env["cf"].paid("/upi/penny-drop") == 1


def test_upi_duplicate_verification_reused(env):
    env["cf"].queue("/upi/penny-drop", upi_ok())
    first = env["api"].post("/api/v1/verification/upi", json=UPI_BODY).json()["data"]
    second = env["api"].post("/api/v1/verification/upi", json=UPI_BODY).json()["data"]
    assert second["reused"] is True and second["verification_id"] == first["verification_id"]
    assert env["cf"].paid("/upi/penny-drop") == 1


def test_upi_in_flight_request_blocks_a_second_paid_call(env):
    db = env["db"]
    db.add(UpiVerification(
        user_id=env["alice"].id, verification_id=kyc.new_verification_id("upi"), merchant_user_id=str(env["alice"].id),
        vpa="other@ybl", customer_name="John Snow", verification_status="PENDING", environment="sandbox",
        consent_given=True, consent_timestamp=datetime.now(timezone.utc), consent_purpose=settings.CASHFREE_UPI_CONSENT_PURPOSE,
    ))
    db.commit()
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    assert response.status_code == 409
    assert env["cf"].requests == []


def test_upi_ownership_and_history(env):
    env["cf"].queue("/upi/penny-drop", upi_ok(), upi_ok(status="INVALID", name=None))
    first = env["api"].post("/api/v1/verification/upi", json=UPI_BODY).json()["data"]
    env["api"].post("/api/v1/verification/upi", json={**UPI_BODY, "vpa": "john2@ybl"})

    own = env["api"].get(f"/api/v1/verification/upi/{first['verification_id']}")
    assert own.status_code == 200

    history = env["api"].get("/api/v1/verification/upi/history", params={"page_size": 1}).json()["data"]
    assert history["pagination"] == {"page": 1, "page_size": 1, "total": 2, "total_pages": 2}
    valid = env["api"].get("/api/v1/verification/upi/history", params={"status": "VALID"}).json()["data"]
    assert [i["verification_id"] for i in valid["items"]] == [first["verification_id"]]
    future = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()
    assert env["api"].get("/api/v1/verification/upi/history", params={"from_date": future}).json()["data"]["items"] == []
    bad = env["api"].get("/api/v1/verification/upi/history", params={"from_date": future, "to_date": "2020-01-01"})
    assert bad.status_code == 422

    env["as_user"](env["bob"])
    assert env["api"].get(f"/api/v1/verification/upi/{first['verification_id']}").status_code == 404
    assert env["api"].get("/api/v1/verification/upi/history").json()["data"]["items"] == []


def test_storage_failure_after_provider_call_rolls_back(env, monkeypatch):
    def broken(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("db down"))

    monkeypatch.setattr(kyc, "finalize_upi_verification", broken)
    env["cf"].queue("/upi/penny-drop", upi_ok())
    response = env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    assert response.status_code == 503
    env["db"].rollback()
    record = env["db"].scalar(select(UpiVerification).where(UpiVerification.user_id == env["alice"].id))
    assert record.verification_status == "PENDING"  # expires as stale, never VALID
    assert env["db"].execute(text("SELECT 1")).scalar() == 1


# ------------------------------------------------------------------ KYC status


def test_kyc_status_rules(env):
    api = env["api"]
    assert api.get("/api/v1/verification/kyc/status").json()["data"]["kyc_status"] == "NOT_STARTED"

    env["cf"].queue("/pan", pan_ok())
    api.post("/api/v1/verification/pan", json=PAN_BODY)
    status = api.get("/api/v1/verification/kyc/status").json()["data"]
    assert status["kyc_status"] == "PARTIALLY_VERIFIED"
    assert status["pan"]["masked_pan"] == "XXXXXX234F" and status["upi"] is None

    env["cf"].queue("/upi/penny-drop", upi_ok())
    api.post("/api/v1/verification/upi", json=UPI_BODY)
    status = api.get("/api/v1/verification/kyc/status").json()["data"]
    assert status["kyc_status"] == "VERIFIED"
    assert status["pan_upi_name_match_result"] == "EXACT_MATCH"


def test_kyc_status_not_verified_when_bank_name_differs(env):
    env["cf"].queue("/pan", pan_ok())
    env["cf"].queue("/upi/penny-drop", upi_ok(name="ARYA STARK"))
    env["api"].post("/api/v1/verification/pan", json=PAN_BODY)
    env["api"].post("/api/v1/verification/upi", json=UPI_BODY)
    status = env["api"].get("/api/v1/verification/kyc/status").json()["data"]
    assert status["kyc_status"] == "PARTIALLY_VERIFIED"


@pytest.mark.parametrize("status,code,expected", [
    (401, "authentication_failed", 503),
    (403, "ip_validation_failed", 503),
    (500, "verification_failed", 502),
])
def test_digilocker_document_outage_keeps_session_open(env, status, code, expected):
    session = start_digilocker(env)
    env["cf"].queue("/digilocker/document/PAN", (status, {"type": "x", "code": code}))
    response = env["api"].get(f"/api/v1/verification/pan/digilocker/{session['verification_id']}/document")
    assert response.status_code == expected
    record = env["db"].scalar(select(PanVerification).where(PanVerification.verification_id == session["verification_id"]))
    assert record.verification_status == "PENDING"
