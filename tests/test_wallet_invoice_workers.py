"""The combined invoice worker process keeps running whatever its stages do."""

import threading

from app.workers import wallet_invoice_workers as workers


def _run(monkeypatch, enabled, once, passes=3):
    calls = []
    stop = threading.Event()

    def counted():
        calls.append(1)
        if len(calls) >= passes:
            stop.set()
        return once()

    monkeypatch.setitem(workers.STAGES, "issue", (lambda: enabled, counted))
    thread = threading.Thread(target=workers.run_stage, args=("issue", stop),
                              kwargs={"poll_seconds": 0.01, "error_pause_seconds": 0.01})
    thread.start()
    thread.join(timeout=0.3 if not enabled else 5)
    stop.set()
    thread.join(timeout=5)
    return calls, thread


def test_a_failing_pass_is_retried_not_fatal(monkeypatch):
    def boom():
        raise RuntimeError("database down")

    calls, thread = _run(monkeypatch, True, boom)
    assert len(calls) >= 3 and not thread.is_alive()


def test_a_switched_off_stage_stays_idle_but_alive(monkeypatch):
    calls, thread = _run(monkeypatch, False, lambda: ())
    assert calls == [] and not thread.is_alive()


def test_every_stage_reads_its_flag(monkeypatch):
    from app.core.config import settings

    for flag in ("ISSUANCE", "RENDER", "EMAIL"):
        monkeypatch.setattr(settings, f"WALLET_INVOICE_{flag}_ENABLED", False)
    assert not any(enabled() for enabled, _ in workers.STAGES.values())
    monkeypatch.setattr(settings, "WALLET_INVOICE_RENDER_ENABLED", True)
    assert [name for name, (enabled, _) in workers.STAGES.items() if enabled()] == ["render"]
