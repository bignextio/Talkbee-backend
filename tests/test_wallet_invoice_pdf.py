"""Synthetic fixtures only. The native group runs in the isolated Linux image."""

import hashlib
import re
import subprocess
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest
from jinja2 import UndefinedError
from pydantic import ValidationError

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_asset_service as assets
from app.services import wallet_invoice_pdf_service as pdf


@pytest.fixture
def data():
    state = {"name": "Synthetic", "code": "TEST"}
    return dict(
        invoice_number="TEST/ONLY/001", issue_date="2026-01-02", payment_date="2026-01-01",
        payment_reference="TEST-PAY", payment_status="paid", currency="INR",
        seller=dict(legal_name="Test only", address=["Sample"], gstin="TEST", state=state),
        customer=dict(name="Synthetic <Buyer>", email="test@example.com",
                      billing_address=["Test"], billing_state=state),
        place_of_supply=state, reverse_charge=False, package_description="Synthetic",
        sac="TEST", package_quantity=1, purchased_coins=500, package_bonus_coins=50,
        offer_bonus_coins=50, total_credited_coins=600, taxable_value="498.00",
        original_amount="500", discount_amount="1", total_amount_paid="499.00",
        tax_components=[dict(name="Synthetic", rate="0.2", amount="1")], total_tax="1",
        amount_in_words="Four hundred ninety nine", tax_amount_in_words="One",
        template_version="v1", branding_version="v1", document_language="en",
    )


def test_frozen_snapshot(data):
    invoice = InvoicePresentation(**data)
    assert invoice.total_amount_paid == Decimal("499")
    assert invoice.customer.billing_address == ("Test",)
    with pytest.raises(ValidationError):
        invoice.total_tax = Decimal(0)
    with pytest.raises(ValidationError):
        invoice.tax_components[0].name = "edit"
    with pytest.raises(ValidationError):
        invoice.customer.name = "edit"


@pytest.mark.parametrize("key,value", [
    ("total_amount_paid", v) for v in ("NaN", "Infinity", "-1", "0", "499.001", 499.0, "498")
] + [
    ("discount_amount", "-1"), ("original_amount", "510"), ("original_amount", None),
    ("total_tax", "2"), ("taxable_value", "NaN"), ("package_quantity", 0),
    ("purchased_coins", 0), ("package_bonus_coins", -1), ("offer_bonus_coins", True),
    ("total_credited_coins", 601), ("total_credited_coins", 600.0),
    ("payment_status", "pending"), ("branding_version", "../v1"), ("template_version", "v2"),
    ("tax_components", [dict(name="test", rate="NaN", amount="1")]),
    ("tax_components", [dict(name="test", rate="-1", amount="1")]),
])
def test_invalid_snapshot(data, key, value):
    data[key] = value
    with pytest.raises(ValidationError):
        InvoicePresentation(**data)


def test_required(data):
    del data["seller"]
    with pytest.raises(ValidationError):
        InvoicePresentation(**data)


def test_autoescape_and_undefined(data, monkeypatch):
    invoice = InvoicePresentation(**data)
    monkeypatch.setattr(assets, "invoice_template", lambda _: "{{ invoice.customer.name }}")
    assert pdf._render_html(invoice) == "Synthetic &lt;Buyer&gt;"
    monkeypatch.setattr(assets, "invoice_template", lambda _: "{{ missing }}")
    with pytest.raises(UndefinedError):
        pdf._render_html(invoice)


def test_lazy_import():
    subprocess.run([sys.executable, "-B", "-c",
                    "import sys; import app.services.wallet_invoice_pdf_service; "
                    "assert 'weasyprint' not in sys.modules"], check=True, timeout=10)


def test_unavailable(data, monkeypatch):
    monkeypatch.setitem(sys.modules, "weasyprint", None)
    with pytest.raises(pdf.RendererUnavailable):
        pdf.render_invoice_pdf(InvoicePresentation(**data))


def test_limits():
    page = SimpleNamespace(width=793.7, height=1122.52)
    pdf._validate_pages([page] * 10)
    with pytest.raises(pdf.InvoiceRenderError):
        pdf._validate_pages([page] * 11)
    with pytest.raises(pdf.InvoiceRenderError):
        pdf._validate_pages([SimpleNamespace(width=1122, height=794)])
    target = pdf._LimitedPDF()
    target.write(b"x" * 5 * 1024 * 1024)
    with pytest.raises(pdf.InvoiceRenderError):
        target.write(b"x")


def test_filename():
    assert pdf.attachment_filename("TEST/ONLY/001") == "TEST-ONLY-001.pdf"
    assert pdf.attachment_filename('../bad\\name\r\n"') == "bad-name.pdf"
    assert pdf.attachment_filename("CON").startswith("invoice-")
    assert pdf.attachment_filename("EMT/26-27/0002") == "EMT-26-27-0002.pdf"
    assert pdf.attachment_filename("..") == pdf.attachment_filename("..")


@pytest.mark.parametrize("bad", [
    "../logo", "/tmp/logo", r"C:\logo.png", "file:///secret", "http://example.invalid/a",
    "https://example.invalid/a", "data:image/png;base64,AA==", "unknown", "invoice-asset:logo?x",
])
def test_asset_denials(bad):
    with pytest.raises(assets.InvoiceAssetError):
        assets.branding_asset("v1", bad)
    with pytest.raises(assets.InvoiceAssetError):
        assets.resolve_resource(bad, b"synthetic")


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "_ROOT", tmp_path)
    logo = tmp_path / "static/branding/v1/emotalker-logo.png"
    logo.parent.mkdir(parents=True)
    return logo


def test_allowlist(root):
    with pytest.raises(assets.InvoiceAssetError):
        assets.branding_asset("v1", "logo")
    root.write_bytes(b"synthetic")
    assert assets.branding_asset("v1", "logo") == b"synthetic"
    with pytest.raises(assets.InvoiceAssetError):
        assets.branding_asset("v2", "logo")
    with pytest.raises(assets.InvoiceAssetError):
        assets.invoice_template("../v1")


def test_symlink(root, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.write_bytes(b"synthetic")
    monkeypatch.setattr(assets, "_ROOT", tmp_path / "app")
    link = tmp_path / "app" / root.relative_to(tmp_path)
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(assets.InvoiceAssetError):
        assets.branding_asset("v1", "logo")


@pytest.fixture
def native_fixture(root, tmp_path, data):
    pytest.importorskip("weasyprint")
    from PIL import Image

    # A synthetic 2x2 swatch, never a production brand asset.
    Image.new("RGB", (2, 2), "blue").save(root)
    template = tmp_path / "templates/invoices/v1/invoice.html"
    template.parent.mkdir(parents=True)
    template.write_text('<img src="{{ logo_url }}">{{ invoice.invoice_number }}', encoding="utf-8")
    return InvoicePresentation(**data), template, root


def test_native_pdf(native_fixture, monkeypatch):
    invoice, _, _ = native_fixture
    result = pdf.render_invoice_pdf(invoice)
    assert result.content.startswith(b"%PDF-") and result.pages == 1
    assert result.checksum == hashlib.sha256(result.content).hexdigest()
    assert result.filename == "TEST-ONLY-001.pdf"
    monkeypatch.setattr(pdf, "MAX_BYTES", 10)
    with pytest.raises(pdf.InvoiceRenderError, match="size limit"):
        pdf.render_invoice_pdf(invoice)


def test_native_page_geometry_and_image(native_fixture, monkeypatch):
    from weasyprint import Document

    # Disable PDF object compression only for inspection of the test artifact.
    write_pdf = Document.write_pdf
    def inspectable(self, **kwargs):
        return write_pdf(self, uncompressed_pdf=True, **kwargs)

    monkeypatch.setattr(Document, "write_pdf", inspectable)
    content = pdf.render_invoice_pdf(native_fixture[0]).content
    box = re.search(rb"/MediaBox\s*\[([^\]]+)\]", content)
    assert box and list(map(float, box[1].split())) == pytest.approx([0, 0, 595.276, 841.89], abs=0.01)
    assert re.search(rb"/Subtype\s*/Image\b", content)


@pytest.mark.parametrize("url", ["http://example.invalid/x", "https://example.invalid/x",
                                "file:///forbidden", "data:text/plain,test"])
def test_native_blocked_resource(native_fixture, url):
    invoice, template, _ = native_fixture
    template.write_text(template.read_text() + f'<img src="{url}">')
    with pytest.raises(pdf.InvoiceRenderError, match="resource denied"):
        pdf.render_invoice_pdf(invoice)


def test_native_required_logo(native_fixture):
    invoice, template, logo = native_fixture
    template.write_text("Synthetic")
    with pytest.raises(pdf.InvoiceRenderError, match="logo"):
        pdf.render_invoice_pdf(invoice)
    logo.unlink()
    with pytest.raises(pdf.InvoiceRenderError):
        pdf.render_invoice_pdf(invoice)


def test_native_page_limit(native_fixture):
    invoice, template, _ = native_fixture
    template.write_text(template.read_text() + '<p style="break-before:page">Test</p>' * 10)
    with pytest.raises(pdf.InvoiceRenderError, match="page count"):
        pdf.render_invoice_pdf(invoice)
