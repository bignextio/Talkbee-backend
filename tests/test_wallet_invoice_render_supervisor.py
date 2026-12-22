import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_wallet_invoice_pdf import data

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_pdf_service as pdf
from app.services import wallet_invoice_render_supervisor as supervisor
from app.workers import wallet_invoice_render_process as wire


@pytest.fixture
def invoice(data, monkeypatch):
    monkeypatch.setattr(supervisor, "_enabled", lambda: True)
    return InvoicePresentation(**data)


def test_disabled(invoice, monkeypatch):
    monkeypatch.setattr(supervisor, "_enabled", lambda: False)
    monkeypatch.setattr(supervisor, "_spawn", lambda _: pytest.fail("started"))
    with pytest.raises(pdf.InvoiceRenderError, match="disabled"):
        supervisor.render_invoice_pdf(invoice)


def test_revalidate(invoice, monkeypatch):
    monkeypatch.setattr(supervisor, "_spawn", lambda _: pytest.fail("started"))
    for invalid in (invoice.model_dump(), invoice.model_copy(update={"total_tax": -1})):
        with pytest.raises(pdf.InvoiceRenderError, match="Invalid invoice"):
            supervisor.render_invoice_pdf(invalid)


def test_start_failure_and_concurrency(invoice, monkeypatch):
    def fail(directory):
        with pytest.raises(pdf.InvoiceRenderError, match="busy"):
            supervisor.render_invoice_pdf(invoice)
        raise OSError(invoice.customer.email)

    monkeypatch.setattr(supervisor, "_spawn", fail)
    for _ in range(2):
        with pytest.raises(pdf.RendererUnavailable) as error:
            supervisor.render_invoice_pdf(invoice)
        assert invoice.customer.email not in str(error.value)


@pytest.mark.parametrize("body", [b"{}", b"x" * (wire.MAX_REQUEST + 1)])
def test_worker_revalidation(tmp_path, body):
    with supervisor._spawn(str(tmp_path)) as child:
        output, _ = child.communicate(body, timeout=5)
        assert child.returncode == 1 and output == b"INVALID_REQUEST"


@pytest.mark.parametrize("change", [
    "checksum", "filename", "signature", "truncated", "extra", "pages", "status", "size"
])
def test_invalid_frame(invoice, change):
    number = invoice.invoice_number
    content = b"%PDF-1.7\n%%EOF"
    fields = list(wire.HEADER.unpack(wire.checked_header(content, 1, number)))
    if change == "checksum":
        fields[3] = bytes(32)
    elif change == "filename":
        fields[4] = b"../test.pdf"
    elif change == "signature":
        content = b"!" + content[1:]
        fields[3] = hashlib.sha256(content).digest()
    elif change == "truncated":
        content = content[:-1]
    elif change == "extra":
        content += b" "
    elif change == "pages":
        fields[2] = pdf.MAX_PAGES + 1
    elif change == "size":
        fields[1] = pdf.MAX_BYTES + 1
    with pytest.raises(pdf.InvoiceRenderError):
        supervisor._decode(int(change == "status"), wire.HEADER.pack(*fields) + content, number)


@pytest.mark.parametrize("program,expected", [
    ("raise SystemExit(17)", pdf.InvoiceRenderError),
    ("print('test@example.com')", pdf.InvoiceRenderError),
    ("sys.stdout.buffer.write(b'x' * 6000000)", pdf.InvoiceRenderError),
    ("print('UNAVAILABLE', end=''); sys.exit(1)", pdf.RendererUnavailable),
])
def test_child_failure(invoice, monkeypatch, program, expected):
    monkeypatch.setattr(supervisor, "_BOOT", "import sys; sys.stdin.buffer.read(); " + program)
    with pytest.raises(expected) as error:
        supervisor.render_invoice_pdf(invoice)
    assert invoice.customer.email not in str(error.value)
    assert "timed out" not in str(error.value)


def test_child_environment(invoice, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_SECRET", "excluded")
    parent = dict(os.environ)
    directories = []
    popen = subprocess.Popen

    def capture(args, **kwargs):
        env = kwargs["env"]
        assert "SYNTHETIC_SECRET" not in env
        assert kwargs["shell"] is False and invoice.customer.email not in repr(args)
        if os.name == "nt":
            directories.append(Path(env["TEMP"]))
        else:
            assert env["HOME"] == "/tmp" and env["XDG_CACHE_HOME"] == "/tmp/.cache"
            directories.append(Path(env["TMPDIR"]))
        return popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture)
    monkeypatch.setattr(supervisor, "_BOOT", "import sys; sys.stdin.buffer.read()")
    with pytest.raises(pdf.InvoiceRenderError):
        supervisor.render_invoice_pdf(invoice)
    assert parent == dict(os.environ)
    assert directories and not directories[0].exists()


def test_native_supervised_render(invoice, monkeypatch, tmp_path):
    from PIL import Image

    for path in (
        "schemas/wallet_invoice_render.py", "services/wallet_invoice_asset_service.py",
        "services/wallet_invoice_pdf_service.py", "workers/wallet_invoice_render_process.py",
    ):
        target = tmp_path / "app" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(supervisor._ROOT / "app" / path, target)
    logo = tmp_path / "app/static/branding/v1/emotalker-logo.png"
    logo.parent.mkdir(parents=True)
    Image.new("RGB", (2, 2)).save(logo)
    template = tmp_path / "app/templates/invoices/v1/invoice.html"
    template.parent.mkdir(parents=True)
    template.write_text('<img src="{{ logo_url }}">{{ invoice.invoice_number }}')
    monkeypatch.setattr(supervisor, "_ROOT", tmp_path)
    result = supervisor.render_invoice_pdf(invoice)
    assert result.pages == 1 and result.filename == "TEST-ONLY-001.pdf"
    assert result.content.startswith(b"%PDF-") and result.content.rstrip().endswith(b"%%EOF")
    assert result.checksum == hashlib.sha256(result.content).hexdigest()
