"""Internal rendering primitive. Not approved for production execution.

The future supervisor must check WALLET_INVOICE_RENDER_ENABLED independently
of issuance, email and download gates. Start one disposable, non-root process
per job without network or host mounts. Set HOME=/tmp and XDG_CACHE_HOME=/tmp/.cache
only in that child, with a 64 MiB writable tmpfs and read-only root. Limit it
to 512 MiB, one CPU and 64 PIDs. Stop accepting output at 10 s and kill/reap
the process group by 15 s. A thread timeout cannot interrupt native rendering.
Isolated fixture tests invoke this primitive directly without production flags.
"""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO

from jinja2 import Environment, StrictUndefined

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_asset_service as assets

MAX_PAGES = 10
MAX_BYTES = 5 * 1024 * 1024
_ENV = Environment(autoescape=True, undefined=StrictUndefined)


class InvoiceRenderError(RuntimeError):
    """Safe to classify without exposing invoice data or local paths."""


class RendererUnavailable(InvoiceRenderError):
    pass


@dataclass(frozen=True)
class RenderedInvoice:
    content: bytes = field(repr=False)
    filename: str
    checksum: str
    pages: int


def attachment_filename(number: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", number).strip("-_")
    if not stem or len(stem) > 100 or re.fullmatch(
        r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", stem, re.I
    ):
        stem = "invoice-" + sha256(number.encode()).hexdigest()[:24]
    return stem + ".pdf"


def _render_html(invoice: InvoicePresentation, *, signed: bool = False) -> str:
    template = _ENV.from_string(assets.invoice_template(invoice.template_version))
    return template.render(invoice=invoice, logo_url=assets.LOGO_URL,
                           signature_url=assets.SIGNATURE_URL if signed else None)


def _renderer():
    try:
        from PIL import Image
        from weasyprint import CSS, HTML
        from weasyprint.urls import FatalURLFetchingError, URLFetcher, URLFetcherResponse
    except (ImportError, OSError):
        raise RendererUnavailable("Invoice renderer unavailable") from None
    return Image, CSS, HTML, FatalURLFetchingError, URLFetcher, URLFetcherResponse


class _LimitedPDF(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_BYTES:
            raise InvoiceRenderError("Invoice PDF exceeds size limit")
        return super().write(data)


def _validate_pages(pages) -> None:
    if not 1 <= len(pages) <= MAX_PAGES:
        raise InvoiceRenderError("Invalid invoice page count")
    # WeasyPrint reports CSS pixels at 96 dpi.
    for page in pages:
        if abs(page.width - 210 * 96 / 25.4) > 0.1 or abs(page.height - 297 * 96 / 25.4) > 0.1:
            raise InvoiceRenderError("Invoice must be A4 portrait")


def render_invoice_pdf(invoice: InvoicePresentation) -> RenderedInvoice:
    """Render only a versioned server template. Call only in an isolated process."""
    try:
        image, css, html, fatal, fetcher, response = _renderer()
        logo = assets.branding_asset(invoice.branding_version, "logo")
        signature = assets.authorized_signature(
            invoice.template_version, invoice.branding_version, invoice.seller.gstin
        )
        for asset in (logo, signature):
            if asset is not None:
                with image.open(BytesIO(asset), formats=["PNG"]) as png:
                    png.load()

        class InvoiceFetcher(fetcher):
            logo_loaded = False
            signature_loaded = False

            def fetch(self, url):
                data = assets.resolve_resource(url, logo, signature)
                self.logo_loaded |= url == assets.LOGO_URL
                self.signature_loaded |= url == assets.SIGNATURE_URL
                return response(url, body=data, headers={"Content-Type": "image/png"})

        resources = InvoiceFetcher(fail_on_errors=True)
        try:
            source = html(string=_render_html(invoice, signed=signature is not None),
                          url_fetcher=resources)
            paper = css(string="@page { size: A4 portrait !important }", url_fetcher=resources)
            document = source.render(stylesheets=[paper])
            _validate_pages(document.pages)
            if not resources.logo_loaded:
                raise InvoiceRenderError("Required logo was not loaded")
            if signature is not None and not resources.signature_loaded:
                raise InvoiceRenderError("Required signature was not loaded")
            output = _LimitedPDF()
            document.write_pdf(target=output)
        except fatal:
            raise InvoiceRenderError("Invoice resource denied") from None
        content = output.getvalue()
        if not content.startswith(b"%PDF-") or not content.rstrip().endswith(b"%%EOF"):
            raise InvoiceRenderError("Invalid invoice PDF")
        return RenderedInvoice(
            content=content,
            filename=attachment_filename(invoice.invoice_number),
            checksum=sha256(content).hexdigest(),
            pages=len(document.pages),
        )
    except InvoiceRenderError:
        raise
    except Exception:
        raise InvoiceRenderError("Invoice rendering failed") from None
