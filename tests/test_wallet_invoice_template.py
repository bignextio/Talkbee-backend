"""Synthetic invoice fixtures only. No production branding or signatures."""
import hashlib
import shutil

import pytest
from jinja2 import UndefinedError
from test_wallet_invoice_pdf import data

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_asset_service as assets
from app.services import wallet_invoice_pdf_service as pdf
from app.services import wallet_invoice_render_supervisor as supervisor


def sample(data):
    region = dict(name="Example State", code="XX")
    return InvoicePresentation(**{
        **data, "seller": dict(legal_name="SYNTHETIC TEST COMPANY", gstin="TEST-ONLY",
                              address=["Suite 100, Example Building", "Sample Business Centre",
                                       "Example Road, Test District", "Example State – 000000"],
                              state=region),
        "customer": dict(name="Synthetic Customer", email="buyer@example.com", billing_state=region, billing_address=["Sample Street, Test City"]),
        "place_of_supply": region, "reverse_charge": False,
        "payment_reference": "test_payment_01234", "invoice_number": "TEST/2026/0001",
        "package_description": "EmoTalker – Coin Package", "sac": "Test only",
        "package_bonus_coins": 0, "offer_bonus_coins": 0, "total_credited_coins": 500,
        "original_amount": None, "discount_amount": "0",
        "tax_components": [dict(name=name, rate="1", amount="5") for name in ("CGST", "SGST")],
        "taxable_value": "500", "total_tax": "10", "total_amount_paid": "510",
        "amount_in_words": "Rupees Five Hundred Ten Only",
        "tax_amount_in_words": "Rupees Ten Only",
    })


def test_template_fields(data):
    html = pdf._render_html(sample(data))
    for value in ("SYNTHETIC TEST COMPANY", "TEST-ONLY", "Example State (XX)",
                  "TEST/2026/0001", "2 Jan 2026", "test_payment_01234", "Synthetic Customer",
                  "Sample Street", "buyer@example.com", "500 COINS", "Coin Package",
                  "SAC: Test only", "CGST @ 1%", "SGST @ 1%", "₹500.00", "₹510.00",
                  "Rupees Five Hundred Ten Only", "Rupees Ten Only", "PAID IN FULL — 1 Jan 2026",
                  assets.LOGO_URL, "Authorised Signatory", "@page", "A4 portrait"):
        assert value in html
    assert assets.SIGNATURE_URL not in html
    with pytest.raises(UndefinedError):
        pdf._ENV.from_string(assets.invoice_template("v1")).render()
    with pytest.raises(assets.InvoiceAssetError):
        assets.invoice_template("../v1")


def test_bonus_discount_and_escape(data):
    data["seller"]["address"] = ["<style>injected</style>"]
    data["tax_components"][0]["name"] = "IGST"
    data.update(package_quantity=3, reverse_charge=True)
    html = pdf._render_html(InvoicePresentation(**data))
    for value in ("&lt;Buyer&gt;", "&lt;style&gt;", "IGST @ 0.2%", "Package bonus: 50",
                  "Offer bonus: 50", "Credited: 600", "−₹1.00", "₹500.00", "<td>3</td>", "Yes"):
        assert value in html
    assert "<style>injected" not in html


def test_missing_stylesheet(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "_ROOT", tmp_path)
    path = tmp_path / assets._TEMPLATES["v1"]
    path.parent.mkdir(parents=True)
    path.write_text("<!-- invoice-style -->")
    with pytest.raises(assets.InvoiceAssetError):
        assets.invoice_template("v1")


def install_fixture(root):
    from PIL import Image, ImageDraw, ImageFont

    for path in ("schemas/wallet_invoice_render.py", "services/wallet_invoice_asset_service.py",
                 "services/wallet_invoice_pdf_service.py", "workers/wallet_invoice_render_process.py",
                 "templates/invoices/v1/invoice.html", "templates/invoices/v1/invoice.css"):
        dest = root / "app" / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(supervisor._ROOT / "app" / path, dest)
    logo = root / "app/static/branding/v1/emotalker-logo.png"
    logo.parent.mkdir(parents=True)
    fixture = Image.new("RGB", (800, 150), "#331943")
    ImageDraw.Draw(fixture).text((400, 75), "SYNTHETIC PREVIEW", fill="white",
                                 font=ImageFont.load_default(size=56), anchor="mm")
    fixture.save(logo)
    return logo


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    logo = install_fixture(tmp_path)
    monkeypatch.setattr(assets, "_ROOT", tmp_path / "app")
    monkeypatch.setattr(supervisor, "_ROOT", tmp_path)
    monkeypatch.setattr(supervisor, "_enabled", lambda: True)
    return logo


def test_native_template_supervisor(isolated, data):
    result = supervisor.render_invoice_pdf(sample(data))
    assert result.pages == 1
    assert result.checksum == hashlib.sha256(result.content).hexdigest()
    isolated.unlink()
    with pytest.raises(pdf.InvoiceRenderError):
        supervisor.render_invoice_pdf(sample(data))


def test_native_signature_authorization(isolated, data, monkeypatch):
    with pytest.raises(assets.InvoiceAssetError):
        assets.resolve_resource(assets.SIGNATURE_URL, b"logo")
    path = isolated.with_name("test-swatch.png")
    shutil.copyfile(isolated, path)
    monkeypatch.setitem(assets._SIGNATURES, ("v1", "v1", "TEST-ONLY"),
                        "static/branding/v1/test-swatch.png")
    assert assets.authorized_signature("v1", "v1", "other") is None
    assert pdf.render_invoice_pdf(sample(data)).pages == 1
    path.unlink()
    with pytest.raises(pdf.InvoiceRenderError):
        pdf.render_invoice_pdf(sample(data))


@pytest.mark.parametrize("url", ["https://example.invalid/font", "file:///forbidden", "data:,x"])
def test_native_css_denied(isolated, data, url):
    css = assets._ROOT / assets._STYLES["v1"]
    with css.open("a") as stream:
        stream.write('body { background-image: url("' + url + '"); }')
    with pytest.raises(pdf.InvoiceRenderError, match="denied"):
        pdf.render_invoice_pdf(sample(data))


def test_native_geometry_and_totals(isolated, data, monkeypatch):
    from weasyprint import Document

    write = Document.write_pdf
    positions = []

    def check(document, **kwargs):
        for page in document.pages:
            assert (page.width, page.height) == pytest.approx((210 * 96 / 25.4, 297 * 96 / 25.4))
            for box in page._page_box.descendants():
                if hasattr(box, "text"):
                    assert box.position_x >= 0 and box.position_x + box.width <= page.width
                    assert box.position_y + box.height <= page.height
                    if box.text.startswith("₹"):
                        positions.append(box.position_x + box.width)
        return write(document, **kwargs)

    monkeypatch.setattr(Document, "write_pdf", check)
    assert pdf.render_invoice_pdf(sample(data)).pages == 1
    assert len(positions) == 5 and max(positions) - min(positions) < 1
    data["customer"].update(name="Long" * 62, billing_address=["Long address " * 17] * 3)
    data["seller"]["address"] = ["Long road " * 20] * 3
    data.update(taxable_value="123456789012345.67", total_amount_paid="123456789012346.67",
                original_amount="123456789012347.67",
                tax_components=[dict(name=f"Tax {n}", rate="1", amount="0.25") for n in range(4)])
    assert 1 < pdf.render_invoice_pdf(InvoicePresentation(**data)).pages <= pdf.MAX_PAGES
