"""Internal parsed data. Construction does not authenticate a payment."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal


class MalformedEvidence(ValueError):
    def __init__(self):
        super().__init__("Invalid payment evidence")


def check_identifier(value: str, prefix: str) -> None:
    # Local limit matches CoinPurchase's 64-character columns.
    if (type(value) is not str or len(value) > 64
            or not re.fullmatch(re.escape(prefix) + r"_[a-zA-Z0-9]+", value)):
        raise MalformedEvidence()


@dataclass(frozen=True, slots=True)
class PaymentData:
    provider: str
    order_id: str
    payment_id: str
    status: str
    captured: bool
    amount: int
    currency: str
    amount_refunded: int
    source: Literal["fetch", "payment.captured", "order.paid"]
    refund_status: str | None = None
    captured_at: datetime | None = None

    def __post_init__(self):
        check_identifier(self.order_id, "order")
        check_identifier(self.payment_id, "pay")
        if (type(self.provider) is not str or self.provider != "razorpay"
                or type(self.source) is not str
                or self.source not in ("fetch", "payment.captured", "order.paid")
                or type(self.currency) is not str or not re.fullmatch("[A-Z]{3}", self.currency)
                or type(self.amount) is not int or self.amount <= 0
                or type(self.amount_refunded) is not int
                or not 0 <= self.amount_refunded <= self.amount):
            raise MalformedEvidence()
        if (type(self.status) is not str
                or self.status not in ("created", "authorized", "failed", "captured", "refunded")
                or self.captured is not (self.status in ("captured", "refunded"))):
            raise MalformedEvidence()
        full = self.amount_refunded == self.amount
        if (full != (self.status == "refunded")
                or (self.amount_refunded and not self.captured)):
            raise MalformedEvidence()
        expected = "full" if full else "partial" if self.amount_refunded else None
        if self.refund_status is not None and (
            type(self.refund_status) is not str or self.refund_status != expected
        ):
            raise MalformedEvidence()
        if self.captured_at is not None and (
            not self.captured or type(self.captured_at) is not datetime
            or self.captured_at.utcoffset() is None
        ):
            raise MalformedEvidence()
