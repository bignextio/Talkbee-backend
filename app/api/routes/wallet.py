"""Authenticated wallet and coin ledger endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.schemas.wallet import WalletBalanceResponse, WalletTransactionResponse

router = APIRouter(prefix="/api/v1/wallet", tags=["Wallet"])

@router.get(
    "", response_model=WalletBalanceResponse, summary="Get My Wallet Balance",
    description="Returns only the integer coin balance belonging to the authenticated user. A missing wallet returns 404; this read endpoint never creates or funds a wallet.",
    responses={200:{"description":"Wallet balance returned."},401:{"description":"Authentication required."},404:{"description":"Wallet not found for the authenticated account."}},
)
def get_wallet(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == current_user.id))
    if wallet is None:
        raise HTTPException(status_code=404, detail="Wallet not found")
    return {"success": True, "data": {"balance_coins": wallet.balance_coins}}

@router.get(
    "/transactions", response_model=WalletTransactionResponse,
    summary="List My Wallet Transactions",
    description="Lists the authenticated user's immutable wallet ledger entries newest first. Amounts are positive integer coins; transaction type indicates debit or credit. Call IDs are null for transactions not associated with calls.",
    responses={200:{"description":"Page of the authenticated user's wallet transactions."},401:{"description":"Authentication required."},422:{"description":"Invalid pagination values."}},
)
def list_wallet_transactions(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Maximum transactions per page (1–100)."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base = select(WalletTransaction).where(WalletTransaction.user_id == current_user.id)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    entries = db.scalars(base.order_by(WalletTransaction.created_at.desc(), WalletTransaction.id.desc()).offset((page - 1) * limit).limit(limit)).all()
    return {"success": True, "data": {"items": [
        {"id": row.id, "type": row.transaction_type, "amount_coins": row.amount_coins,
         "description": row.description, "call_id": row.call_id, "created_at": row.created_at}
        for row in entries
    ], "total": total, "page": page, "limit": limit}}
