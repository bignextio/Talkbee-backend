"""Run image-dependent cases in the isolated rendering image."""
from hashlib import sha256
from pathlib import Path
import shutil

import pytest
from test_wallet_invoice_pdf import data
from test_wallet_invoice_template import install_fixture

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_asset_service as assets
from app.services import wallet_invoice_email_service as email


def test_email_disabled(data, monkeypatch):
    monkeypatch.setattr(email, "_enabled", lambda: False)
    with pytest.raises(email.EmailPresentationError, match="disabled"):
        email.render_payment_email(InvoicePresentation(**data), archived_pdf=b"", archived_sha256="")


def test_untrusted_email_version():
    with pytest.raises(assets.InvoiceAssetError):
        assets.payment_templates("../v1")


@pytest.fixture
def render(tmp_path, monkeypatch, data):
    install_fixture(tmp_path)
    target = tmp_path / "app/templates/emails"
    target.mkdir()
    for path in assets._EMAILS["v1"]:
        shutil.copyfile(assets._ROOT / path, target / Path(path).name)
    monkeypatch.setattr(assets, "_ROOT", tmp_path / "app")
    monkeypatch.setattr(email, "_enabled", lambda: True)
    archive = b"%PDF-1.7\nsynthetic\n%%EOF"

    def run(digest=sha256(archive).hexdigest()):
        return email.render_payment_email(InvoicePresentation(**data), archived_pdf=archive,
                                          archived_sha256=digest)
    return run


def test_native_email_fields(render, data):
    data["invoice_number"] = "../../TEST/001"
    result = render()
    assert result.subject == "EmoTalker – Payment Successful!"
    assert result.attachment_filename == "TEST-001.pdf"
    assert result.attachment_type == "application/pdf"
    assert result.logo_png == assets.branding_asset("v1", "logo")
    assert result.html.count("cid:" + result.logo_cid) == 1
    assert 'alt="EmoTalker"' in result.html
    assert "Hi Synthetic &lt;Buyer&gt;," in result.html
    assert "Hi Synthetic <Buyer>," in result.text
    assert "<table" not in result.text and "cid:" not in result.text
    for body in (result.html, result.text):
        for value in ("500 COINS", "Package bonus: 50", "Offer bonus: 50", "Credited: 600",
                      "₹499.00", "../../TEST/001", "1 Jan 2026", "TEST-001.pdf", "Test only"):
            assert value in body


def test_native_email_long_values(render, data):
    data["customer"]["name"] = "A" * 255
    data.update(taxable_value="123456789012345.67", total_amount_paid="123456789012346.67",
                original_amount="123456789012347.67")
    result = render()
    for body in (result.text, result.html):
        assert "A" * 255 in body and "₹123456789012346.67" in body


def test_native_email_archive_mismatch(render):
    with pytest.raises(email.EmailPresentationError):
        render("0" * 64)


def test_native_email_missing_logo(render):
    (assets._ROOT / assets._BRANDING["v1", "logo"]).unlink()
    with pytest.raises(email.EmailPresentationError):
        render()


@pytest.mark.parametrize("extra", [
    "{{ required_missing }}", '<img src="https://example.invalid/pixel">',
    '<div style="background:url(file:///local)"></div>', '<script>alert(1)</script>',
    '<style>@import "https://example.invalid/css";</style>',
])
def test_native_email_forbidden_template(render, extra):
    path = assets._ROOT / assets._EMAILS["v1"][0]
    with path.open("a", encoding="utf-8") as stream:
        stream.write(extra)
    with pytest.raises(email.EmailPresentationError):
        render()
