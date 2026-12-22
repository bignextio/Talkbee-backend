"""Single-request binary protocol. Only the supervisor starts this module."""

import sys
from hashlib import sha256
from struct import Struct

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services import wallet_invoice_pdf_service as pdf

MAX_REQUEST = 64 * 1024
# Version, byte count, pages, SHA-256, zero-padded ASCII attachment name.
HEADER = Struct("!4sIB32s104s")
MAX_RESPONSE = HEADER.size + pdf.MAX_BYTES


def checked_header(content: bytes, pages: int, number: str) -> bytes:
    if not (
        0 < len(content) <= pdf.MAX_BYTES
        and content.startswith(b"%PDF-")
        and content.rstrip().endswith(b"%%EOF")
        and type(pages) is int and 1 <= pages <= pdf.MAX_PAGES
    ):
        raise ValueError
    return HEADER.pack(
        b"INV1", len(content), pages, sha256(content).digest(),
        pdf.attachment_filename(number).encode("ascii"),
    )


def main() -> int:
    try:
        request = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(request) > MAX_REQUEST:
            raise ValueError
        invoice = InvoicePresentation.model_validate_json(request)
    except ValueError:
        sys.stdout.buffer.write(b"INVALID_REQUEST")
        return 1

    try:
        result = pdf.render_invoice_pdf(invoice)
        header = checked_header(result.content, result.pages, invoice.invoice_number)
        if (result.filename != pdf.attachment_filename(invoice.invoice_number)
                or result.checksum != sha256(result.content).hexdigest()):
            raise ValueError
    except pdf.RendererUnavailable:
        sys.stdout.buffer.write(b"UNAVAILABLE")
        return 1
    except Exception:
        sys.stdout.buffer.write(b"RENDER_FAILED")
        return 1

    sys.stdout.buffer.write(header)
    sys.stdout.buffer.write(result.content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
