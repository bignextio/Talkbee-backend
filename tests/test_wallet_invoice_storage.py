"""Offline tests for the private invoice storage contract."""

from dataclasses import FrozenInstanceError
from hashlib import sha256
from uuid import UUID

import pytest

from app.services import wallet_invoice_storage_service as storage


INVOICE_ID = UUID("11111111-1111-4111-8111-111111111111")
DOCUMENT_ID = UUID("22222222-2222-4222-8222-222222222222")
NIL_ID = UUID(int=0)

KEY = (
    "wallet-invoices/v1/"
    "11111111-1111-4111-8111-111111111111/"
    "22222222-2222-4222-8222-222222222222.pdf"
)

CONTENT = b"%PDF-1.7\nSynthetic fixture\n%%EOF\n"
DIGEST = sha256(CONTENT).hexdigest()


def metadata():
    return storage.ArchiveMetadata(
        KEY, DIGEST, len(CONTENT)
    )


def verify(content, digest=None, size=None):
    storage.validate_pdf(
        content,
        expected_sha256=(
            sha256(content).hexdigest()
            if digest is None else digest
        ),
        expected_size=(
            len(content) if size is None else size
        ),
    )


def test_canonical_key():
    assert storage.generate_object_key(
        INVOICE_ID, DOCUMENT_ID
    ) == KEY
    assert storage.validate_object_key(KEY) == KEY


def test_stable_key():
    assert storage.generate_object_key(
        INVOICE_ID, DOCUMENT_ID
    ) == storage.generate_object_key(
        INVOICE_ID, DOCUMENT_ID
    )


def test_distinct_document_keys():
    assert storage.generate_object_key(
        INVOICE_ID, DOCUMENT_ID
    ) != storage.generate_object_key(
        INVOICE_ID, UUID(int=3)
    )


@pytest.mark.parametrize("invoice_id,document_id", [
    (NIL_ID, DOCUMENT_ID),
    (INVOICE_ID, NIL_ID),
    (str(INVOICE_ID), DOCUMENT_ID),
    (INVOICE_ID, str(DOCUMENT_ID)),
    (None, DOCUMENT_ID),
    (INVOICE_ID, None),
    (True, DOCUMENT_ID),
    (INVOICE_ID, 123),
])
def test_invalid_identifiers(invoice_id, document_id):
    with pytest.raises(storage.InvalidObjectKey):
        storage.generate_object_key(
            invoice_id, document_id
        )


@pytest.mark.parametrize("key", [
    "",
    None,
    123,
    True,
    KEY.encode(),
    "../invoice.pdf",
    "/tmp/invoice.pdf",
    r"C:\invoice.pdf",
    "https://example.test/invoice.pdf",
    KEY.upper(),
    KEY + "\n",
    KEY + "\x00",
    KEY + " ",
    " " + KEY,
    KEY.replace("/v1/", "/v2/"),
    KEY.replace("/v1/", "/../"),
    KEY.replace("/v1/", "/./"),
    KEY.replace("/v1/", "//v1/"),
    KEY.replace("/v1/", "/%2e%2e/"),
    KEY.replace("/", "\\"),
    KEY.replace(".pdf", ".html"),
    KEY + "?download=true",
    KEY + "#fragment",
    KEY.replace(str(INVOICE_ID), str(NIL_ID)),
    KEY.replace(str(DOCUMENT_ID), str(NIL_ID)),
    "x" * 513,
])
def test_invalid_object_keys(key):
    with pytest.raises(storage.InvalidObjectKey):
        storage.validate_object_key(key)


@pytest.mark.parametrize("digest", [
    "",
    None,
    True,
    123,
    "a" * 63,
    "a" * 65,
    "A" * 64,
    "g" * 64,
    DIGEST + "\n",
    DIGEST.encode(),
])
def test_invalid_checksums(digest):
    with pytest.raises(storage.StorageIntegrityError):
        storage.validate_checksum(digest)


def test_valid_checksum():
    assert storage.validate_checksum(DIGEST) == DIGEST


@pytest.mark.parametrize("size", [
    0,
    -1,
    storage.MAX_PDF_BYTES + 1,
    True,
    False,
    None,
    "100",
    100.0,
])
def test_invalid_sizes(size):
    with pytest.raises(storage.StorageIntegrityError):
        storage.validate_size(size)


@pytest.mark.parametrize("size", [
    1,
    100,
    storage.MAX_PDF_BYTES,
])
def test_valid_sizes(size):
    assert storage.validate_size(size) == size


def test_valid_pdf_markers():
    verify(CONTENT)


@pytest.mark.parametrize("suffix", [
    b"",
    b"\n",
    b"\r\n",
    b" ",
    b"\t",
])
def test_allowed_trailing_whitespace(suffix):
    verify(CONTENT.rstrip() + suffix)


@pytest.mark.parametrize("content", [
    b"",
    b"not a PDF",
    b"%PDF-1.7\nmissing end marker",
    b"missing header\n%%EOF",
    b"%PDF-1.7\n%%EOF\nunexpected content",
    b" %PDF-1.7\n%%EOF",
])
def test_invalid_pdf_markers(content):
    with pytest.raises(storage.InvalidPDF):
        storage.validate_pdf(
            content,
            expected_sha256=sha256(content).hexdigest(),
            expected_size=max(1, len(content)),
        )


@pytest.mark.parametrize("content", [
    bytearray(CONTENT),
    memoryview(CONTENT),
    CONTENT.decode(),
    None,
    123,
    True,
])
def test_invalid_pdf_types(content):
    with pytest.raises(storage.InvalidPDF):
        storage.validate_pdf(
            content,
            expected_sha256=DIGEST,
            expected_size=len(CONTENT),
        )


def test_maximum_pdf_size():
    prefix = b"%PDF-1.7\n"
    suffix = b"\n%%EOF"
    content = (
        prefix
        + b"x" * (
            storage.MAX_PDF_BYTES
            - len(prefix)
            - len(suffix)
        )
        + suffix
    )
    assert len(content) == storage.MAX_PDF_BYTES
    verify(content)


def test_oversized_pdf():
    content = (
        b"%PDF-1.7\n"
        + b"x" * storage.MAX_PDF_BYTES
        + b"\n%%EOF"
    )
    with pytest.raises(storage.InvalidPDF):
        storage.validate_pdf(
            content,
            expected_sha256=sha256(content).hexdigest(),
            expected_size=storage.MAX_PDF_BYTES,
        )


def test_checksum_mismatch():
    with pytest.raises(storage.StorageIntegrityError):
        verify(CONTENT, digest="0" * 64)


def test_size_mismatch():
    with pytest.raises(storage.StorageIntegrityError):
        verify(CONTENT, size=len(CONTENT) + 1)


def test_same_length_content_tampering():
    changed = CONTENT.replace(b"Synthetic", b"Corrupted")
    assert len(changed) == len(CONTENT)
    with pytest.raises(storage.StorageIntegrityError):
        verify(changed, digest=DIGEST)


def test_archive_metadata():
    result = metadata()
    assert result.object_key == KEY
    assert result.sha256 == DIGEST
    assert result.size_bytes == len(CONTENT)
    assert result.mime_type == "application/pdf"


def test_metadata_is_frozen():
    with pytest.raises(FrozenInstanceError):
        metadata().sha256 = "0" * 64


@pytest.mark.parametrize("mime_type", [
    "",
    None,
    True,
    "text/html",
    "application/octet-stream",
    "Application/PDF",
    "application/pdf; charset=utf-8",
])
def test_invalid_mime_type(mime_type):
    with pytest.raises(storage.InvalidPDF):
        storage.ArchiveMetadata(
            KEY, DIGEST, len(CONTENT), mime_type
        )


def test_metadata_validates_key():
    with pytest.raises(storage.InvalidObjectKey):
        storage.ArchiveMetadata(
            "../invoice.pdf", DIGEST, len(CONTENT)
        )


def test_metadata_validates_checksum():
    with pytest.raises(storage.StorageIntegrityError):
        storage.ArchiveMetadata(
            KEY, "invalid", len(CONTENT)
        )


def test_metadata_validates_size():
    with pytest.raises(storage.StorageIntegrityError):
        storage.ArchiveMetadata(KEY, DIGEST, 0)


@pytest.mark.parametrize("error", [
    storage.InvalidObjectKey,
    storage.InvalidPDF,
    storage.StorageIntegrityError,
    storage.StorageConflict,
    storage.StorageNotFound,
    storage.StorageUnavailable,
])
def test_storage_exception_hierarchy(error):
    assert issubclass(error, storage.InvoiceStorageError)


def test_contract_has_no_public_url_or_delete_operation():
    contract = storage.PrivateInvoiceStorage
    assert callable(contract.put_if_absent)
    assert callable(contract.read_verified)
    assert not hasattr(contract, "delete")
    assert not hasattr(contract, "public_url")
