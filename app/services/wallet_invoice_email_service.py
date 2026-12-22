"""Present an already archived wallet invoice. No transport or PDF generation."""
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO

from jinja2 import Environment, StrictUndefined

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_asset_service as assets
from app.services.wallet_invoice_pdf_service import MAX_BYTES, attachment_filename

_HTML = Environment(undefined=StrictUndefined, autoescape=True)
_TEXT = Environment(undefined=StrictUndefined, autoescape=False)
_SUBJECT = "EmoTalker – Payment Successful!"
_CID = "wallet-logo-v1@emotalker"


class EmailPresentationError(RuntimeError):
    pass


@dataclass(frozen=True)
class PaymentEmail:
    subject: str
    html: str = field(repr=False)
    text: str = field(repr=False)
    logo_cid: str
    logo_png: bytes = field(repr=False)
    attachment_filename: str
    attachment_sha256: str
    attachment_size: int
    attachment_type: str = "application/pdf"


class _Resources(HTMLParser):
    """Guard the fixed email template against accidental remote content."""
    images = 0
    in_style = False

    @staticmethod
    def check_css(css):
        if any(token in css.lower() for token in ("url(", "@import", "image-set(", "\\", "/*")):
            raise ValueError

    def handle_starttag(self, tag, attrs):
        if tag not in ("html", "head", "meta", "title", "style", "body", "table", "tr",
                       "td", "img", "h1", "p", "div", "strong", "br"):
            raise ValueError
        self.in_style = tag == "style"
        if tag == "img":
            self.images += 1
            if [v for k, v in attrs if k == "src"] != ["cid:" + _CID]:
                raise ValueError
        for key, value in attrs:
            if key == "style":
                self.check_css(value)
            elif key == "src" and tag == "img":
                continue
            elif key not in ("lang", "charset", "name", "content", "role", "width",
                             "cellspacing", "cellpadding", "bgcolor", "align", "alt",
                             "class", "aria-hidden"):
                raise ValueError

    def handle_data(self, data):
        if self.in_style:
            self.check_css(data)

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False


def _enabled():
    from app.core.config import settings

    return settings.WALLET_INVOICE_EMAIL_ENABLED


def render_payment_email(invoice: InvoicePresentation, *, archived_pdf: bytes,
                         archived_sha256: str) -> PaymentEmail:
    """Require the download archive's bytes and separately persisted digest."""
    if not _enabled():
        raise EmailPresentationError("Invoice email disabled")
    try:
        if type(invoice) is not InvoicePresentation:
            raise ValueError
        i = InvoicePresentation.model_validate_json(invoice.model_dump_json(warnings="error"))
        if not (type(archived_pdf) is bytes and 0 < len(archived_pdf) <= MAX_BYTES
                and archived_pdf.startswith(b"%PDF-") and archived_pdf.rstrip().endswith(b"%%EOF")
                and sha256(archived_pdf).hexdigest() == archived_sha256):
            raise ValueError

        from PIL import Image

        logo = assets.branding_asset(i.branding_version, "logo")
        with Image.open(BytesIO(logo), formats=["PNG"]) as image:
            image.load()
        html_source, text_source = assets.payment_templates(i.template_version)
        filename = attachment_filename(i.invoice_number)
        bonus = ""
        if i.package_bonus_coins or i.offer_bonus_coins:
            bonus = (f"Package bonus: {i.package_bonus_coins} · Offer bonus: {i.offer_bonus_coins}"
                     f" · Credited: {i.total_credited_coins}")
        symbol = "₹" if i.currency == "INR" else i.currency + " "
        context = dict(i=i, filename=filename, cid=_CID, subject=_SUBJECT, bonus=bonus,
                       amount=f"{symbol}{i.total_amount_paid:.2f}",
                       date=f"{i.payment_date.day} {i.payment_date:%b %Y}")
        html = _HTML.from_string(html_source).render(context)
        text = _TEXT.from_string(text_source).render(context)
        guard = _Resources()
        guard.feed(html)
        guard.close()
        if guard.images != 1 or not text.strip():
            raise ValueError
        return PaymentEmail(_SUBJECT, html, text, _CID, logo, filename,
                            archived_sha256, len(archived_pdf))
    except Exception:
        raise EmailPresentationError("Invalid payment email presentation") from None
