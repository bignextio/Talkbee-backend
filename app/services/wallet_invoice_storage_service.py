"""Provider-neutral private invoice archive contract.

No database access, network access, storage configuration or provider
dependencies. Concrete adapters must enforce atomic conditional writes
and bounded, integrity-verified reads.
"""

import re
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from typing import Protocol
from uuid import UUID

MAX_PDF_BYTES = 5 * 1024 * 1024
PDF_MIME_TYPE = "application/pdf"

_UUID_PATTERN = (
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12}"
)

_KEY_PATTERN = re.compile(
    rf"wallet-invoices/v1/{_UUID_PATTERN}/{_UUID_PATTERN}[.]pdf",
    re.ASCII,
)

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}", re.ASCII)


class InvoiceStorageError(RuntimeError):
    """Storage failure without sensitive object or customer details."""


class InvalidObjectKey(InvoiceStorageError):
    pass


class InvalidPDF(InvoiceStorageError):
    pass


class StorageIntegrityError(InvoiceStorageError):
    pass


class StorageConflict(InvoiceStorageError):
    pass


class StorageNotFound(InvoiceStorageError):
    pass


class StorageUnavailable(InvoiceStorageError):
    """Storage outcome may be uncertain; reconcile before retrying."""


def validate_object_key(object_key: str) -> str:
    """Accept only the canonical server-generated v1 key format."""
    if (
        type(object_key) is not str
        or _KEY_PATTERN.fullmatch(object_key) is None
    ):
        raise InvalidObjectKey("Invalid invoice object key")

    parts = object_key.split("/")
    invoice_id = UUID(parts[2])
    document_id = UUID(parts[3][:-4])

    if invoice_id.int == 0 or document_id.int == 0:
        raise InvalidObjectKey("Invalid invoice archive identifiers")

    return object_key


def generate_object_key(
    invoice_id: UUID,
    document_id: UUID,
) -> str:
    """Construct a stable key without customer-identifying data."""
    if (
        type(invoice_id) is not UUID
        or type(document_id) is not UUID
        or invoice_id.int == 0
        or document_id.int == 0
    ):
        raise InvalidObjectKey("Invalid invoice archive identifiers")

    return validate_object_key(
        f"wallet-invoices/v1/{invoice_id}/{document_id}.pdf"
    )


def validate_checksum(checksum: str) -> str:
    if (
        type(checksum) is not str
        or _SHA256_PATTERN.fullmatch(checksum) is None
    ):
        raise StorageIntegrityError("Invalid invoice checksum")

    return checksum


def validate_size(size_bytes: int) -> int:
    if (
        type(size_bytes) is not int
        or not 1 <= size_bytes <= MAX_PDF_BYTES
    ):
        raise StorageIntegrityError("Invalid invoice archive size")

    return size_bytes


def validate_pdf(
    content: bytes,
    *,
    expected_sha256: str,
    expected_size: int,
) -> None:
    """Verify bounded bytes, PDF markers, size and SHA256.

    Marker checks are not a complete PDF parser or content scanner.
    Only trusted renderer output is eligible for archiving.
    """
    validate_checksum(expected_sha256)
    validate_size(expected_size)

    if (
        type(content) is not bytes
        or not 1 <= len(content) <= MAX_PDF_BYTES
    ):
        raise InvalidPDF("Invalid invoice PDF size or type")

    if (
        not content.startswith(b"%PDF-")
        or not content.rstrip().endswith(b"%%EOF")
    ):
        raise InvalidPDF("Invalid invoice PDF markers")

    if len(content) != expected_size:
        raise StorageIntegrityError("Invoice archive size mismatch")

    actual_sha256 = sha256(content).hexdigest()

    if not compare_digest(actual_sha256, expected_sha256):
        raise StorageIntegrityError("Invoice archive checksum mismatch")


@dataclass(frozen=True, slots=True)
class ArchiveMetadata:
    object_key: str
    sha256: str
    size_bytes: int
    mime_type: str = PDF_MIME_TYPE

    def __post_init__(self) -> None:
        validate_object_key(self.object_key)
        validate_checksum(self.sha256)
        validate_size(self.size_bytes)

        if (
            type(self.mime_type) is not str
            or self.mime_type != PDF_MIME_TYPE
        ):
            raise InvalidPDF("Invalid invoice archive MIME type")


class PrivateInvoiceStorage(Protocol):
    """Internal archive interface, not an authorization boundary.

    Implementations must not expose public URLs, overwrite existing
    objects, or provide unrestricted deletion.
    """

    def put_if_absent(
        self,
        metadata: ArchiveMetadata,
        content: bytes,
    ) -> ArchiveMetadata:
        """Atomically create a complete private object.

        Existing identical bytes are an idempotent success.
        Different existing bytes raise StorageConflict.

        Validate content before writing and verify persisted bytes
        before reporting success. Never expose a partial object.
        """
        ...

    def read_verified(
        self,
        metadata: ArchiveMetadata,
    ) -> bytes:
        """Return private bytes after bounded integrity verification.

        Missing objects raise StorageNotFound.
        Corrupted objects raise StorageIntegrityError or InvalidPDF.
        Storage failures raise StorageUnavailable.

        The caller must establish invoice ownership or internal
        worker authorization before invoking this method.
        """
        ...
