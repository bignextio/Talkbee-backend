"""Wire contract only. This module neither queues events nor issues invoices."""

from uuid import UUID


WALLET_INVOICE_EVENT_PREFIX = "wallet.invoice."
WALLET_INVOICE_ISSUE_EVENT = WALLET_INVOICE_EVENT_PREFIX + "issue"


def invoice_issue_deduplication_key(invoice_id: UUID) -> str:
    if type(invoice_id) is not UUID:
        raise ValueError("Invoice identity must be a UUID")
    return f"{WALLET_INVOICE_ISSUE_EVENT}:{invoice_id}"


def validate_invoice_event(
    *, event_type: str, aggregate_id: UUID, payload: dict, deduplication_key: str
) -> UUID:
    """Return the invoice identity only when every wire field agrees."""
    if type(event_type) is not str or event_type != WALLET_INVOICE_ISSUE_EVENT:
        raise ValueError("Unsupported wallet invoice event")
    expected_key = invoice_issue_deduplication_key(aggregate_id)
    # Exact equality also rejects UUID spellings accepted by UUID() such as hex.
    if (type(payload) is not dict or payload.keys() != {"invoice_id"}
            or type(payload["invoice_id"]) is not str
            or payload["invoice_id"] != str(aggregate_id)):
        raise ValueError("Invalid wallet invoice payload")
    if type(deduplication_key) is not str or deduplication_key != expected_key:
        raise ValueError("Invalid wallet invoice deduplication key")
    return aggregate_id
