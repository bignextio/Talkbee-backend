"""Server-owned resources shared by invoice PDF and payment email rendering."""

from pathlib import Path


class InvoiceAssetError(RuntimeError):
    """A requested resource is not approved or unavailable."""


_ROOT = Path(__file__).resolve().parents[1]
_BRANDING = {("v1", "logo"): "static/branding/v1/emotalker-logo.png"}
_TEMPLATES = {"v1": "templates/invoices/v1/invoice.html"}
_STYLES = {"v1": "templates/invoices/v1/invoice.css"}
_EMAILS = {"v1": ("templates/emails/wallet_payment_success_v1.html",
                  "templates/emails/wallet_payment_success_v1.txt")}
# Populate only for a new, authorized seller GSTIN and document version.
_SIGNATURES: dict[tuple[str, str, str], str] = {}
SIGNATURE_URL = "invoice-asset:signature"
LOGO_URL = "invoice-asset:logo"


def _read(relative: str | None) -> bytes:
    if relative is None:
        raise InvoiceAssetError("Unsupported invoice resource")
    # Only fixed manifest entries under a read-only deployment root are trusted.
    path = _ROOT / relative
    try:
        resolved = path.resolve(strict=True)
        if resolved != path or not resolved.is_relative_to(_ROOT) or not resolved.is_file():
            raise InvoiceAssetError("Invalid invoice resource")
        data = resolved.read_bytes()
    except (OSError, RuntimeError):
        raise InvoiceAssetError("Invoice resource unavailable") from None
    if not data:
        raise InvoiceAssetError("Empty invoice resource")
    return data


def branding_asset(version: str, asset_id: str) -> bytes:
    return _read(_BRANDING.get((version, asset_id)))


def payment_templates(version: str) -> tuple[str, str]:
    try:
        html, plain = _EMAILS[version]
        return _read(html).decode("utf-8"), _read(plain).decode("utf-8")
    except (KeyError, UnicodeError):
        raise InvoiceAssetError("Invalid payment email template") from None


def invoice_template(version: str) -> str:
    try:
        source = _read(_TEMPLATES.get(version)).decode("utf-8")
        marker = "<!-- invoice-style -->"
        if marker in source:
            css = _read(_STYLES.get(version)).decode("utf-8")
            source = source.replace(marker, f"<style>{css}</style>")
        return source
    except UnicodeError:
        raise InvoiceAssetError("Invalid invoice template") from None


def authorized_signature(version: str, branding: str, gstin: str) -> bytes | None:
    path = _SIGNATURES.get((version, branding, gstin))
    return _read(path) if path is not None else None


def resolve_resource(url: str, logo: bytes, signature: bytes | None = None) -> bytes:
    if url == SIGNATURE_URL and signature:
        return signature
    if url != LOGO_URL:
        raise InvoiceAssetError("Forbidden invoice resource")
    return logo
