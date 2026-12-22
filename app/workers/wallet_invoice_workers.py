"""Run the wallet invoice workers together: issue, render/archive PDF, email.

    python -m app.workers.wallet_invoice_workers

Each stage polls on its own thread and reads its feature flag on every pass, so
the process stays up (and the container with it) while invoices are switched
off, and picks the work up as soon as a flag is on after a restart. A failing
pass is logged and retried after a pause; it never stops the other stages.

Pipeline: a paid purchase creates an invoice intent (WALLET_INVOICE_ISSUANCE_ENABLED)
-> issue: number and tax snapshot -> render: PDF into private storage
(WALLET_INVOICE_RENDER_ENABLED) -> email with the PDF (WALLET_INVOICE_EMAIL_ENABLED).
"""

import logging
import signal
import threading
from collections.abc import Callable

from app.core.config import settings
from app.services.wallet_invoice_trusted_resolver import production_resolver
from app.workers import (
    wallet_invoice_email_worker as email,
    wallet_invoice_issuance_worker as issuance,
    wallet_invoice_render_worker as render,
)

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
ERROR_PAUSE_SECONDS = 30.0


def _issue_once():
    return issuance.run_once(production_resolver, limit=4)


def _render_once():
    return render.run_once(limit=1)


def _email_once():
    return email.run_once(limit=4)


STAGES: dict[str, tuple[Callable[[], bool], Callable[[], tuple]]] = {
    "issue": (lambda: settings.WALLET_INVOICE_ISSUANCE_ENABLED, _issue_once),
    "render": (lambda: settings.WALLET_INVOICE_RENDER_ENABLED, _render_once),
    "email": (lambda: settings.WALLET_INVOICE_EMAIL_ENABLED, _email_once),
}


def summarize(results) -> str:
    """Count outcomes, with error codes, without customer data: "ready=1 retry(oserror)=1"."""
    counts: dict[str, int] = {}
    for result in results:
        status = getattr(result, "status", result)
        status = getattr(status, "value", status)
        code = getattr(result, "code", None) or getattr(result, "error", None)
        key = f"{status}({code})" if code else str(status)
        counts[key] = counts.get(key, 0) + 1
    return " ".join(f"{key}={count}" for key, count in sorted(counts.items()))


def run_stage(name: str, stop: threading.Event, *, poll_seconds: float = POLL_SECONDS,
              error_pause_seconds: float = ERROR_PAUSE_SECONDS) -> None:
    enabled, once = STAGES[name]
    while not stop.is_set():
        pause = poll_seconds
        if enabled():
            try:
                results = once()
                if results:
                    logger.info("Invoice %s pass: %s", name, summarize(results))
                    pause = 0  # more work may be waiting
            except Exception as exc:  # noqa: BLE001 - keep the other stages alive
                logger.error("Invoice %s pass failed (%s)", name, type(exc).__name__)
                pause = error_pause_seconds
        stop.wait(pause)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    logger.info(
        "Invoice workers: issue=%s render=%s email=%s storage=%s",
        settings.WALLET_INVOICE_ISSUANCE_ENABLED, settings.WALLET_INVOICE_RENDER_ENABLED,
        settings.WALLET_INVOICE_EMAIL_ENABLED, settings.WALLET_INVOICE_STORAGE_PROVIDER,
    )
    threads = [threading.Thread(target=run_stage, args=(name, stop), name=f"invoice-{name}", daemon=True)
               for name in STAGES]
    for thread in threads:
        thread.start()
    stop.wait()
    for thread in threads:
        thread.join(timeout=30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
