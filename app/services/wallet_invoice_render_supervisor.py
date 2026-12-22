"""One slot per Python process, not across API workers or replicas.

Deploy in a separate non-root, network-disabled slot with read-only root,
64 MiB /tmp, 512 MiB RAM, one CPU, 64 PIDs and dropped capabilities.
Neither Popen nor the environment allowlist supplies these restrictions.
Linux uses a process group. Windows targets only the single renderer.
"""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_pdf_service as pdf
from app.workers import wallet_invoice_render_process as wire

SOFT_SECONDS = 10
HARD_SECONDS = 15
_SLOT = threading.BoundedSemaphore(1)
_ROOT = Path(__file__).resolve().parents[2]
_BOOT = (
    "import os,sys; sys.path.insert(0,os.getcwd()); "
    "from app.workers.wallet_invoice_render_process import main; raise SystemExit(main())"
)


def _enabled():
    from app.core.config import settings

    return settings.WALLET_INVOICE_RENDER_ENABLED


def _spawn(directory):
    if os.name == "nt":
        env = dict(SystemRoot=os.environ["SystemRoot"], TEMP=directory,
                   TMP=directory, USERPROFILE=directory)
    else:
        env = dict(HOME="/tmp", XDG_CACHE_HOME="/tmp/.cache", TMPDIR=directory)
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _BOOT], cwd=_ROOT, env=env,
        shell=False, start_new_session=os.name == "posix",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _remaining(deadline):
    return max(0, deadline - time.monotonic())


def _signal(child, force):
    try:
        if os.name == "posix":
            os.killpg(child.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            child.kill()
        else:
            child.terminate()
    except ProcessLookupError:
        pass


def _stop(child, hard):
    _signal(child, False)
    try:
        child.wait(timeout=_remaining(hard))
    except subprocess.TimeoutExpired:
        pass
    # Also remove remaining group members if the leader exited on TERM.
    _signal(child, True)
    child.wait(timeout=1)


def _decode(status, response, number):
    if status == 1 and response == b"UNAVAILABLE":
        raise pdf.RendererUnavailable("Invoice renderer unavailable")
    if status or not wire.HEADER.size < len(response) <= wire.MAX_RESPONSE:
        raise pdf.InvoiceRenderError("Invalid renderer response")
    header = response[:wire.HEADER.size]
    content = response[wire.HEADER.size:]
    _, _, pages, digest, _ = wire.HEADER.unpack(header)
    try:
        if header != wire.checked_header(content, pages, number):
            raise ValueError
    except ValueError:
        raise pdf.InvoiceRenderError("Invalid renderer response") from None
    return pdf.RenderedInvoice(content, pdf.attachment_filename(number), digest.hex(), pages)


def _execute(request, number, directory):
    start = time.monotonic()
    soft, hard = start + SOFT_SECONDS, start + HARD_SECONDS
    try:
        child = _spawn(directory)
    except OSError:
        raise pdf.RendererUnavailable("Invoice renderer unavailable") from None

    response = b""

    def exchange():
        # Keep blocking pipe operations off the deadline controller.
        nonlocal response
        try:
            with child.stdin:
                child.stdin.write(request)
            response = child.stdout.read(wire.MAX_RESPONSE + 1)
        except OSError:
            pass
        finally:
            child.stdout.close()

    pump = threading.Thread(target=exchange, daemon=True)
    try:
        pump.start()
        pump.join(_remaining(soft))
        if pump.is_alive():
            raise subprocess.TimeoutExpired("renderer", SOFT_SECONDS)
        if len(response) > wire.MAX_RESPONSE:
            raise pdf.InvoiceRenderError("Invalid renderer response")
        status = child.wait(timeout=_remaining(soft))
        if not _remaining(soft):
            raise subprocess.TimeoutExpired("renderer", SOFT_SECONDS)
    except subprocess.TimeoutExpired:
        raise pdf.InvoiceRenderError("Invoice rendering timed out") from None
    finally:
        if child.poll() is None or pump.is_alive():
            _stop(child, hard)
        elif os.name == "posix":
            _signal(child, True)
        if pump.ident is None:
            child.stdin.close()
            child.stdout.close()
        else:
            pump.join(1)
    return _decode(status, response, number)


def render_invoice_pdf(invoice: InvoicePresentation) -> pdf.RenderedInvoice:
    """The production boundary. No per-call switches or caller-supplied assets."""
    if not _enabled():
        raise pdf.InvoiceRenderError("Invoice rendering disabled")
    if not _SLOT.acquire(blocking=False):
        raise pdf.InvoiceRenderError("Invoice renderer busy")
    try:
        try:
            if type(invoice) is not InvoicePresentation:
                raise ValueError
            request = invoice.model_dump_json(warnings="error").encode()
            if len(request) > wire.MAX_REQUEST:
                raise ValueError
            validated = InvoicePresentation.model_validate_json(request)
        except Exception:
            raise pdf.InvoiceRenderError("Invalid invoice presentation") from None
        with tempfile.TemporaryDirectory() as directory:
            return _execute(request, validated.invoice_number, directory)
    except pdf.InvoiceRenderError:
        raise
    except Exception:
        raise pdf.InvoiceRenderError("Invoice rendering failed") from None
    finally:
        _SLOT.release()
