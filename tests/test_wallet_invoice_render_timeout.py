import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from test_wallet_invoice_pdf import data

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_render_supervisor as supervisor
from app.services.wallet_invoice_pdf_service import InvoiceRenderError


def test_defaults():
    assert (supervisor.SOFT_SECONDS, supervisor.HARD_SECONDS) == (10, 15)


@pytest.fixture
def stall(monkeypatch, data):
    monkeypatch.setattr(supervisor, "_enabled", lambda: True)
    monkeypatch.setattr(supervisor, "SOFT_SECONDS", 0.65)
    monkeypatch.setattr(supervisor, "HARD_SECONDS", 1.25)
    children = []
    spawn = supervisor._spawn

    def capture(directory):
        child = spawn(directory)
        children.append((child, Path(directory)))
        return child

    monkeypatch.setattr(supervisor, "_spawn", capture)

    def run(setup):
        monkeypatch.setattr(supervisor, "_BOOT", (
            "import sys, signal, time, os, subprocess\n"
            "sys.stdin.buffer.read()\n" + setup + "\ntime.sleep(30)"
        ))
        start = time.monotonic()
        with pytest.raises(InvoiceRenderError, match="timed out"):
            supervisor.render_invoice_pdf(InvoicePresentation(**data))
        elapsed = time.monotonic() - start
        child, directory = children[0]
        assert child.poll() is not None and not directory.exists()
        assert 0.6 <= elapsed < 4
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(child.pid, 0)
        return child.returncode, elapsed

    return run


def test_stalled_child(stall):
    status, _ = stall("")
    assert status == (-signal.SIGTERM if os.name == "posix" else 1)


@pytest.mark.skipif(os.name != "posix", reason="Windows terminate is forceful")
def test_hard_kill(stall):
    status, elapsed = stall("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    assert status == -signal.SIGKILL and elapsed >= 1.24


@pytest.mark.skipif(os.name != "posix", reason="POSIX session signals")
def test_group_termination(stall):
    status, _ = stall("""
descendant = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(8)'])
def on_term(*_):
    sys.exit(23 if descendant.wait() == -signal.SIGTERM else 24)
signal.signal(signal.SIGTERM, on_term)
""")
    assert status == 23
