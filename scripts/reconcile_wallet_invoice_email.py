"""Internal operator command; never exposed as an HTTP endpoint."""
import argparse
from uuid import UUID
from app.services.wallet_invoice_email_reconciliation_service import reconcile_email_delivery

parser = argparse.ArgumentParser()
parser.add_argument("--invoice-id", required=True, type=UUID)
parser.add_argument("--delivery-id", required=True, type=UUID)
parser.add_argument("--operator", required=True)
parser.add_argument("--outcome", required=True, choices=("confirmed_submission", "confirmed_non_submission", "unresolved"))
parser.add_argument("--reason", required=True)
parser.add_argument("--evidence", required=True)
args = parser.parse_args()
print(reconcile_email_delivery(invoice_id=args.invoice_id, delivery_id=args.delivery_id,
                               operator_identity=args.operator, outcome=args.outcome,
                               reason=args.reason, evidence=args.evidence))
