"""Per-user wallet, call and engagement metrics for personalized offers.

Everything is computed from the existing tables (wallets, wallet_transactions,
coin_purchases, calls, refresh_tokens); nothing is estimated or invented.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import case, distinct, func, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.coin_purchase import CoinPurchase
from app.models.refresh_token import RefreshToken
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction


CONSUMPTION_WINDOW_DAYS = 30


def _aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat them as UTC."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _days_since(value: datetime | None, now: datetime) -> float | None:
    value = _aware(value)
    if value is None:
        return None
    return max(0.0, (now - value).total_seconds() / 86400)


@dataclass
class UserBehaviorProfile:
    user_id: uuid.UUID
    computed_at: datetime

    # Wallet
    balance_coins: int = 0
    total_coins_purchased: int = 0
    total_coins_spent: int = 0
    paid_purchase_count: int = 0
    total_amount_spent: Decimal = Decimal("0")
    average_recharge_amount: Decimal = Decimal("0")
    average_recharge_coins: float = 0.0
    last_purchase_at: datetime | None = None
    last_purchase_package_id: uuid.UUID | None = None
    last_purchase_total_coins: int = 0
    most_frequent_package_id: uuid.UUID | None = None
    purchases_last_7_days: int = 0
    purchases_last_30_days: int = 0
    purchases_last_90_days: int = 0
    amount_spent_last_90_days: Decimal = Decimal("0")
    average_days_between_recharges: float | None = None

    # Consumption (ledger debits)
    coins_spent_last_30_days: int = 0
    coins_spent_since_last_purchase: int = 0
    average_daily_coin_consumption: float = 0.0

    # Calls (as caller, connected calls only)
    total_audio_calls: int = 0
    total_video_calls: int = 0
    total_call_seconds: int = 0
    average_call_seconds: float = 0.0
    coins_consumed_by_calls: int = 0
    last_call_at: datetime | None = None
    calls_last_7_days: int = 0
    calls_last_30_days: int = 0
    active_call_days_last_30_days: int = 0

    # Engagement
    last_login_at: datetime | None = None
    last_activity_at: datetime | None = None
    days_since_last_purchase: float | None = None
    days_since_last_call: float | None = None
    days_since_last_activity: float | None = None

    extra: dict = field(default_factory=dict)

    @property
    def total_calls(self) -> int:
        return self.total_audio_calls + self.total_video_calls

    @property
    def video_call_share(self) -> float:
        return self.total_video_calls / self.total_calls if self.total_calls else 0.0

    @property
    def consumed_ratio_of_last_recharge(self) -> float | None:
        if self.last_purchase_total_coins <= 0:
            return None
        return self.coins_spent_since_last_purchase / self.last_purchase_total_coins

    def to_dict(self) -> dict:
        """JSON-safe snapshot, used for offer metadata and admin previews."""
        data = asdict(self)
        data.update(
            total_calls=self.total_calls,
            video_call_share=round(self.video_call_share, 4),
            consumed_ratio_of_last_recharge=(
                None if self.consumed_ratio_of_last_recharge is None
                else round(self.consumed_ratio_of_last_recharge, 4)
            ),
        )
        for key, value in list(data.items()):
            if isinstance(value, Decimal):
                data[key] = str(value)
            elif isinstance(value, datetime):
                data[key] = _aware(value).isoformat()
            elif isinstance(value, uuid.UUID):
                data[key] = str(value)
            elif isinstance(value, float):
                data[key] = round(value, 4)
        return data


def build_user_profile(db: Session, user_id: uuid.UUID, now: datetime | None = None) -> UserBehaviorProfile:
    now = now or datetime.now(timezone.utc)
    profile = UserBehaviorProfile(user_id=user_id, computed_at=now)
    d7, d30, d90 = (now - timedelta(days=days) for days in (7, 30, 90))

    profile.balance_coins = db.scalar(
        select(Wallet.balance_coins).where(Wallet.user_id == user_id)
    ) or 0

    # --- purchases -----------------------------------------------------------
    paid = (CoinPurchase.user_id == user_id) & (CoinPurchase.payment_status == "paid")
    row = db.execute(
        select(
            func.count(CoinPurchase.id),
            func.coalesce(func.sum(CoinPurchase.total_coins), 0),
            func.coalesce(func.sum(CoinPurchase.amount), 0),
            func.max(CoinPurchase.paid_at),
            func.min(CoinPurchase.paid_at),
            func.coalesce(func.sum(case((CoinPurchase.paid_at >= d7, 1), else_=0)), 0),
            func.coalesce(func.sum(case((CoinPurchase.paid_at >= d30, 1), else_=0)), 0),
            func.coalesce(func.sum(case((CoinPurchase.paid_at >= d90, 1), else_=0)), 0),
            func.coalesce(func.sum(case((CoinPurchase.paid_at >= d90, CoinPurchase.amount), else_=0)), 0),
        ).where(paid)
    ).one()
    (count, coins, amount, last_paid, first_paid, p7, p30, p90, amount90) = row
    profile.paid_purchase_count = int(count)
    profile.total_coins_purchased = int(coins)
    profile.total_amount_spent = Decimal(amount or 0)
    profile.last_purchase_at = _aware(last_paid)
    profile.purchases_last_7_days, profile.purchases_last_30_days, profile.purchases_last_90_days = (
        int(p7), int(p30), int(p90),
    )
    profile.amount_spent_last_90_days = Decimal(amount90 or 0)
    if count:
        profile.average_recharge_amount = (profile.total_amount_spent / count).quantize(Decimal("0.01"))
        profile.average_recharge_coins = profile.total_coins_purchased / count
        if count > 1 and first_paid is not None and last_paid is not None:
            span = (_aware(last_paid) - _aware(first_paid)).total_seconds() / 86400
            profile.average_days_between_recharges = span / (count - 1)

        last = db.execute(
            select(CoinPurchase.package_id, CoinPurchase.total_coins)
            .where(paid)
            .order_by(CoinPurchase.paid_at.desc(), CoinPurchase.id.desc())
            .limit(1)
        ).first()
        if last is not None:
            profile.last_purchase_package_id, profile.last_purchase_total_coins = last[0], int(last[1])
        profile.most_frequent_package_id = db.scalar(
            select(CoinPurchase.package_id)
            .where(paid)
            .group_by(CoinPurchase.package_id)
            .order_by(func.count().desc(), func.max(CoinPurchase.paid_at).desc())
            .limit(1)
        )

    # --- consumption (ledger debits) -----------------------------------------
    debits = (WalletTransaction.user_id == user_id) & (WalletTransaction.transaction_type == "debit")
    total_spent, spent30, first_debit = db.execute(
        select(
            func.coalesce(func.sum(WalletTransaction.amount_coins), 0),
            func.coalesce(func.sum(case((WalletTransaction.created_at >= d30, WalletTransaction.amount_coins), else_=0)), 0),
            func.min(WalletTransaction.created_at),
        ).where(debits)
    ).one()
    profile.total_coins_spent = int(total_spent)
    profile.coins_spent_last_30_days = int(spent30)
    if first_debit is not None and spent30:
        # Average over the days the user has actually been spending, capped
        # at the window, so new users get their real rate.
        days_active = min(CONSUMPTION_WINDOW_DAYS, max(1.0, _days_since(first_debit, now)))
        profile.average_daily_coin_consumption = profile.coins_spent_last_30_days / days_active
    if profile.last_purchase_at is not None:
        profile.coins_spent_since_last_purchase = int(db.scalar(
            select(func.coalesce(func.sum(WalletTransaction.amount_coins), 0))
            .where(debits, WalletTransaction.created_at >= profile.last_purchase_at)
        ) or 0)

    # --- calls ---------------------------------------------------------------
    connected = (Call.caller_id == user_id) & Call.connected_at.is_not(None)
    call_row = db.execute(
        select(
            func.coalesce(func.sum(case((Call.call_type == "audio", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Call.call_type == "video", 1), else_=0)), 0),
            func.coalesce(func.sum(Call.duration_seconds), 0),
            func.coalesce(func.sum(Call.coins_charged), 0),
            func.max(Call.connected_at),
            func.coalesce(func.sum(case((Call.connected_at >= d7, 1), else_=0)), 0),
            func.coalesce(func.sum(case((Call.connected_at >= d30, 1), else_=0)), 0),
        ).where(connected)
    ).one()
    audio, video, seconds, call_coins, last_call, c7, c30 = call_row
    profile.total_audio_calls, profile.total_video_calls = int(audio), int(video)
    profile.total_call_seconds = int(seconds)
    profile.coins_consumed_by_calls = int(call_coins)
    profile.last_call_at = _aware(last_call)
    profile.calls_last_7_days, profile.calls_last_30_days = int(c7), int(c30)
    if profile.total_calls:
        profile.average_call_seconds = profile.total_call_seconds / profile.total_calls
    profile.active_call_days_last_30_days = int(db.scalar(
        select(func.count(distinct(func.date(Call.connected_at)))).where(connected, Call.connected_at >= d30)
    ) or 0)

    # --- engagement ----------------------------------------------------------
    # Refresh tokens are issued at sign-in and on every token refresh, so the
    # newest one is the best "last app activity" signal the backend keeps.
    profile.last_login_at = _aware(db.scalar(
        select(func.max(RefreshToken.created_at)).where(RefreshToken.user_id == user_id)
    ))
    activity = [t for t in (profile.last_call_at, profile.last_purchase_at, profile.last_login_at) if t is not None]
    profile.last_activity_at = max(activity) if activity else None
    profile.days_since_last_purchase = _days_since(profile.last_purchase_at, now)
    profile.days_since_last_call = _days_since(profile.last_call_at, now)
    # Win-back looks at calls and purchases only: opening the app is not
    # "coming back" if the user never calls or buys.
    transactional = [t for t in (profile.last_call_at, profile.last_purchase_at) if t is not None]
    profile.days_since_last_activity = _days_since(max(transactional), now) if transactional else None
    return profile


@dataclass(frozen=True)
class PlatformStats:
    """Platform-wide averages used by relative rules (high-value user)."""

    average_spend_per_paying_user_90_days: Decimal
    paying_users_90_days: int


def build_platform_stats(db: Session, now: datetime | None = None, window_days: int = 90) -> PlatformStats:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)
    per_user = (
        select(CoinPurchase.user_id, func.sum(CoinPurchase.amount).label("spend"))
        .where(CoinPurchase.payment_status == "paid", CoinPurchase.paid_at >= since)
        .group_by(CoinPurchase.user_id)
        .subquery()
    )
    users, average = db.execute(select(func.count(), func.avg(per_user.c.spend))).one()
    return PlatformStats(
        average_spend_per_paying_user_90_days=Decimal(average or 0).quantize(Decimal("0.01")),
        paying_users_90_days=int(users or 0),
    )
