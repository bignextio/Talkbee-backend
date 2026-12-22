"""Integration tests for the approved wallet invoice branding.

Synthetic invoices only. No database, payment provider, storage
provider or email transport calls. Native PDF tests must run in
the isolated Linux rendering environment.
"""

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256

import sys

import pytest

from test_wallet_invoice_presentation import issued

from app.services import wallet_invoice_email_service as email_service
from app.services.wallet_invoice_asset_service import branding_asset
from app.services.wallet_invoice_pdf_service import (
    render_invoice_pdf,
)
from app.services.wallet_invoice_presentation_service import (
    build_invoice_presentation,
)


LOGO_SHA256 = (
    "632c628328d88e721056180f6877617f"
    "8ec00516171f4301d42a6fe1cf4b6916"
)


def test_approved_branding_asset():
    logo = branding_asset("v1", "logo")

    assert len(logo) == 204912
    assert logo.startswith(b"\x89PNG\r\n\x1a\n")
    assert sha256(logo).hexdigest() == LOGO_SHA256


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Native invoice rendering requires Linux",
)
@pytest.mark.parametrize(
    "offer,inter,expected_coins",
    [
        (False, False, 550),
        (True, True, 600),
    ],
    ids=["standard-intra-state", "discounted-inter-state"],
)
def test_branded_pdf_and_email(
    monkeypatch, offer, inter, expected_coins
):

    presentation = build_invoice_presentation(
        issued(offer=offer, inter=inter)
    )

    assert presentation.total_credited_coins == expected_coins

    pdf = _render_and_verify_layout(
        monkeypatch, presentation, inter=inter
    )

    assert pdf.content.startswith(b"%PDF-")
    assert pdf.content.rstrip().endswith(b"%%EOF")
    assert sha256(pdf.content).hexdigest() == pdf.checksum
    assert pdf.pages == 1
    assert 0 < len(pdf.content) <= 5 * 1024 * 1024

    with monkeypatch.context() as patch:
        patch.setattr(email_service, "_enabled", lambda: True)

        email = email_service.render_payment_email(
            presentation,
            archived_pdf=pdf.content,
            archived_sha256=pdf.checksum,
        )

    assert email.attachment_sha256 == pdf.checksum
    assert email.attachment_size == len(pdf.content)
    assert email.attachment_filename == pdf.filename
    assert sha256(email.logo_png).hexdigest() == LOGO_SHA256
    assert f"cid:{email.logo_cid}" in email.html
    assert "\u20b9499.00" in email.html
    assert "\u20b9499.00" in email.text

    message = EmailMessage()
    message["Subject"] = email.subject
    message["From"] = "sender@example.invalid"
    message["To"] = "recipient@example.invalid"

    message.set_content(email.text)
    message.add_alternative(email.html, subtype="html")

    message.get_payload()[-1].add_related(
        email.logo_png,
        maintype="image",
        subtype="png",
        cid=f"<{email.logo_cid}>",
        disposition="inline",
    )

    message.add_attachment(
        pdf.content,
        maintype="application",
        subtype="pdf",
        filename=email.attachment_filename,
    )

    parsed = BytesParser(policy=policy.default).parsebytes(
        message.as_bytes()
    )

    attachments = [
        part for part in parsed.walk()
        if part.get_content_type() == "application/pdf"
    ]

    assert len(attachments) == 1
    assert attachments[0].get_payload(decode=True) == pdf.content

    logos = [
        part for part in parsed.walk()
        if part.get_content_type() == "image/png"
    ]

    assert len(logos) == 1
    assert logos[0].get_payload(decode=True) == email.logo_png
    assert logos[0]["Content-ID"] == f"<{email.logo_cid}>"


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Native invoice rendering requires Linux",
)
@pytest.mark.parametrize(
    "paid,long_customer,long_seller",
    [
        ("99999999.99", False, False),
        ("499.00", True, False),
        ("99999999.99", True, True),
    ],
    ids=[
        "maximum-purchase-amount",
        "long-customer-details",
        "combined-long-content",
    ],
)
def test_branded_long_content(
    monkeypatch, paid, long_customer, long_seller
):
    from decimal import Decimal
    from app.services.wallet_invoice_pdf_service import _render_html

    invoice = issued(
        offer=False,
        inter=False,
        paid=paid,
    )

    if long_customer:
        invoice.buyer_snapshot["name"] = "Customer" + "X" * 247
        invoice.buyer_snapshot["billing_address"] = [
            f"Building {n} " + ("Synthetic billing address " * 8).strip()
            for n in range(1, 9)
        ]

    if long_seller:
        invoice.seller_snapshot["legal_name"] = (
            "Synthetic Seller " + "X" * 238
        )
        invoice.seller_snapshot["address"] = [
            f"Office {n} " + ("Synthetic seller address " * 8).strip()
            for n in range(1, 9)
        ]

    presentation = build_invoice_presentation(invoice)

    assert presentation.total_amount_paid == Decimal(paid)

    if long_customer:
        assert len(presentation.customer.name) == 255
        assert len(presentation.customer.billing_address) == 8

    if long_seller:
        assert len(presentation.seller.legal_name) == 255
        assert len(presentation.seller.address) == 8

    if paid == "99999999.99":
        assert presentation.amount_in_words == (
            "Nine Crore Ninety-Nine Lakh Ninety-Nine Thousand "
            "Nine Hundred Ninety-Nine Rupees and "
            "Ninety-Nine Paise Only"
        )

    html = _render_html(presentation)

    assert presentation.customer.name in html
    assert presentation.seller.legal_name in html
    assert presentation.amount_in_words in html

    for line in presentation.customer.billing_address:
        assert line in html

    for line in presentation.seller.address:
        assert line in html

    pdf = _render_and_verify_layout(
        monkeypatch, presentation, inter=False
    )

    assert pdf.content.startswith(b"%PDF-")
    assert pdf.content.rstrip().endswith(b"%%EOF")
    assert sha256(pdf.content).hexdigest() == pdf.checksum
    expected_pages = (
        3 if long_seller else 2 if long_customer else 1
    )
    assert pdf.pages == expected_pages
    assert 1 <= pdf.pages <= 10
    assert 0 < len(pdf.content) <= 5 * 1024 * 1024

    with monkeypatch.context() as patch:
        patch.setattr(email_service, "_enabled", lambda: True)

        email = email_service.render_payment_email(
            presentation,
            archived_pdf=pdf.content,
            archived_sha256=pdf.checksum,
        )

    assert email.attachment_sha256 == pdf.checksum
    assert email.attachment_size == len(pdf.content)
    assert email.attachment_filename == pdf.filename
    assert sha256(email.logo_png).hexdigest() == LOGO_SHA256

    print(
        f"Amount={paid}, "
        f"Pages={pdf.pages}, "
        f"PDF bytes={len(pdf.content)}, "
        f"Words={len(presentation.amount_in_words)} characters"
    )


def _render_and_verify_layout(monkeypatch, presentation, *, inter):
    """Inspect the native layout before PDF serialization.

    Uses WeasyPrint's internal page-box API.
    Keep this version-dependent inspection confined to tests.
    """
    from app.services import wallet_invoice_pdf_service as service

    original_validate = service._validate_pages
    captured = []

    def capture_pages(pages):
        original_validate(pages)
        captured.extend(pages)

    def extract_text(box):
        return " ".join(
            node.text
            for node in box.descendants()
            if isinstance(getattr(node, "text", None), str)
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            service, "_validate_pages", capture_pages
        )
        pdf = render_invoice_pdf(presentation)

    assert len(captured) == pdf.pages

    summary_pages = []

    for number, page in enumerate(captured, start=1):
        root = page._page_box

        margin_boxes = [
            box for box in root.children
            if type(box).__name__ == "MarginBox"
        ]

        footer = " ".join(
            extract_text(box) for box in margin_boxes
        ).strip()

        if number == 1:
            assert not footer
        else:
            assert presentation.invoice_number in footer
            assert f"Page {number} of {pdf.pages}" in footer

        summary_boxes = [
            box for box in root.descendants()
            if getattr(box, "element_tag", None) == "table"
            and type(box).__name__ == "TableBox"
            and box.element is not None
            and "summary" in (
                box.element.get("class", "").split()
            )
        ]

        for box in summary_boxes:
            summary_pages.append(number)
            text = extract_text(box)

            assert "Taxable value" in text
            assert "Total (incl. GST)" in text

            if inter:
                assert "IGST" in text
                assert "CGST" not in text
                assert "SGST" not in text
            else:
                assert "CGST" in text
                assert "SGST" in text
                assert "IGST" not in text

    assert len(summary_pages) == 1

    return pdf

