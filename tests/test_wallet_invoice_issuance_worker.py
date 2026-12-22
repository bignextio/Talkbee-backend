from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.workers import wallet_invoice_issuance_worker as worker


@pytest.fixture
def claim(monkeypatch):
    monkeypatch.setattr(worker.settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    monkeypatch.setattr(worker, "SessionLocal", lambda: pytest.fail("unexpected database access"))
    return worker.Claim(uuid4(), uuid4(), 1, datetime.now(timezone.utc), 0)


def test_disabled(claim, monkeypatch):
    monkeypatch.setattr(worker.settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    def forbidden(*args):
        pytest.fail("unexpected resolution or issuance")
    monkeypatch.setattr(worker, "finalize_wallet_invoice", forbidden)
    assert worker.run_once(forbidden) == worker.claim_batch() == ()
    assert worker.process_claim(claim, forbidden).status == worker.Status.DISABLED


@pytest.mark.parametrize("size", [True, 0, -1, 2.5, worker.MAX_BATCH + 1])
def test_batch_bounds(claim, size):
    with pytest.raises(ValueError, match="batch_size"):
        worker.claim_batch(size)


def test_configuration_error_before_claim(claim):
    with pytest.raises(ValueError, match="resolver_required"):
        worker.run_once(None)


@pytest.mark.parametrize("error,code", [
    (worker.PersistenceFailure, "invoice_retry_persistence"),
    (worker.RetryableResolutionError, "invoice_retry_persistence"),
    (worker.IntegrityConflict, "invoice_hold_integrity"),
    (worker.InvalidInvocation, "invoice_hold_input"),
    (worker.AllocationFailure, "invoice_hold_allocation"),
    (RuntimeError, "invoice_hold_unexpected"),
])
def test_sanitized_errors(claim, monkeypatch, error, code, caplog):
    def fail(*args):
        raise error("private details")
    monkeypatch.setattr(worker, "_resolve", fail)
    monkeypatch.setattr(worker, "_record_failure", lambda c, value: (c, value))
    assert worker.process_claim(claim, fail) == (claim, code)
    assert "private details" not in caplog.text


def test_unexpected_failure_logs_safe_structured_diagnostics(claim, monkeypatch, caplog):
    class SensitiveFailure(RuntimeError):
        pass

    def fail(*args):
        raise SensitiveFailure("secret-payment-signature customer@example.com")

    monkeypatch.setattr(worker, "_resolve", fail)
    monkeypatch.setattr(worker, "_record_failure", lambda c, value: (c, value))

    with caplog.at_level("ERROR", logger=worker.logger.name):
        assert worker.process_claim(claim, fail) == (claim, "invoice_hold_unexpected")

    record = next(r for r in caplog.records if r.name == worker.logger.name)
    assert record.invoice_id == str(claim.invoice_id)
    assert record.outbox_event_id == str(claim.event_id)
    assert record.attempt == claim.attempt
    assert record.error_classification == "invoice_hold_unexpected"
    assert record.exception_type == "SensitiveFailure"
    assert "wallet_invoice_issuance_worker.py" in record.sanitized_traceback
    assert record.exc_info is None
    assert "secret-payment-signature" not in caplog.text
    assert "customer@example.com" not in caplog.text


def test_unavailable_database(claim, monkeypatch):
    def fail():
        raise RuntimeError("private details")
    monkeypatch.setattr(worker, "SessionLocal", fail)
    with pytest.raises(worker.WorkerUnavailable, match="claim_unconfirmed") as caught:
        worker.claim_batch()
    assert caught.value.__context__ is None
    result = worker.process_claim(claim, fail)
    assert result.status == worker.Status.UNCONFIRMED
    assert "private details" not in repr(result)
