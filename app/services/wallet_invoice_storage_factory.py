"""Configuration boundary for private invoice storage adapters."""

from pathlib import Path

from app.core.config import Settings, settings
from app.services.wallet_invoice_local_storage import LocalInvoiceStorage
from app.services.wallet_invoice_storage_service import (
    PrivateInvoiceStorage, StorageUnavailable,
)


def configured_invoice_storage(config: Settings | None = None) -> PrivateInvoiceStorage:
    config = config or settings
    provider = config.WALLET_INVOICE_STORAGE_PROVIDER
    if provider == "none":
        raise StorageUnavailable("Invoice storage is not configured")
    if provider == "local":
        root = config.WALLET_INVOICE_STORAGE_ROOT.strip()
        if not root:
            raise StorageUnavailable("Invoice storage root is not configured")
        return LocalInvoiceStorage(Path(root))
    raise StorageUnavailable("Unsupported invoice storage provider")
