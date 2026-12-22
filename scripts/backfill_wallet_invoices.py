"""Queue invoices for coin purchases paid while invoicing was switched off.

    python -m scripts.backfill_wallet_invoices --since 2026-12-01           # list only
    python -m scripts.backfill_wallet_invoices --since 2026-12-01 --apply   # queue them

Only paid Razorpay purchases from --since (IST date) onwards that have no
invoice yet are touched. Each gets the same invoice intent a new purchase gets;
the invoice workers then issue, render and email it. Safe to re-run: a purchase
that already has an invoice is skipped. Needs WALLET_INVOICE_ISSUANCE_ENABLED.
"""

import argparse
import sys
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import CoinPurchase, WalletInvoice
from app.services.wallet_invoice_intent_service import InvoiceIntentConflict, create_wallet_invoice_intent


def candidates(db, since: datetime, limit: int):
    return db.scalars(
        select(CoinPurchase.id)
        .outerjoin(WalletInvoice, WalletInvoice.purchase_id == CoinPurchase.id)
        .where(
            CoinPurchase.payment_status == "paid",
            CoinPurchase.payment_provider == "razorpay",
            CoinPurchase.paid_at >= since,
            WalletInvoice.id.is_(None),
        )
        .order_by(CoinPurchase.paid_at, CoinPurchase.id)
        .limit(limit)
    ).all()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", required=True, type=date.fromisoformat, help="First IST date, YYYY-MM-DD.")
    parser.add_argument("--limit", type=int, default=500, help="Most purchases per run (default 500).")
    parser.add_argument("--apply", action="store_true", help="Queue the invoices. Without it, only list them.")
    args = parser.parse_args(argv)

    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        print("WALLET_INVOICE_ISSUANCE_ENABLED is off; nothing would be queued.", file=sys.stderr)
        return 2
    since = datetime.combine(args.since, time.min, tzinfo=ZoneInfo("Asia/Kolkata"))

    queued = skipped = 0
    with SessionLocal() as db:
        ids = candidates(db, since, args.limit)
        db.rollback()  # end the read so each purchase gets its own transaction
        print(f"{len(ids)} paid purchase(s) since {args.since} without an invoice.")
        if not args.apply:
            for purchase_id in ids:
                print(f"  would queue {purchase_id}")
            print("Dry run. Add --apply to queue them.")
            return 0
        for purchase_id in ids:
            try:
                with db.begin():
                    purchase = db.get(CoinPurchase, purchase_id)
                    create_wallet_invoice_intent(db, purchase)
                queued += 1
                print(f"  queued {purchase_id}")
            except InvoiceIntentConflict as exc:
                skipped += 1
                print(f"  skipped {purchase_id}: {exc}")
    print(f"Queued {queued}, skipped {skipped}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
