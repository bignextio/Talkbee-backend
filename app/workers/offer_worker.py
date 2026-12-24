"""Expire and generate personalized coin offers; run with ``python -m app.workers.offer_worker``.

Each tick (OFFER_WORKER_POLL_SECONDS) expires overdue offers. Once per
``offer_settings.generation_interval_minutes`` one worker claims a generation
pass and analyzes eligible users in batches of OFFER_GENERATION_BATCH_SIZE,
one transaction per user. Caps, cooldowns and the open-offer unique index keep
it from creating duplicates even if passes overlap.

Each tick also retries registration bonuses that failed during sign-in, and
expires overdue promotional (bonus) coins one wallet per transaction, so
balances drop even for users who are not active. It also runs the referral
sweeps: first-purchase qualification, expiry of referrals that never qualified
and removal of old IP hashes.
"""

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.registration_bonus import BonusGrant
from app.models.user import User
from app.models.wallet import Wallet
from app.services.offer_behavior_service import build_platform_stats
from app.services.registration_bonus_service import pending_bonus_user_ids, process_registration_bonus
from app.services import referral_service
from app.services.wallet_service import expire_promo_coins_locked
from app.services.personalized_offer_service import (
    PersonalizedOfferService,
    claim_generation_run,
    eligible_user_ids,
    finish_generation_run,
)

logger = logging.getLogger(__name__)

EXPIRY_BATCH = 500


def expire_offers() -> int:
    total = 0
    while True:
        with SessionLocal() as db:
            expired = PersonalizedOfferService(db).expire_due(limit=EXPIRY_BATCH)
            db.commit()
        total += expired
        if expired < EXPIRY_BATCH:
            return total


def expire_promo_coins(now: datetime | None = None, limit: int = EXPIRY_BATCH) -> int:
    """Expire overdue bonus coins in up to ``limit`` wallets; returns coins removed."""
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        wallet_ids = db.scalars(
            select(BonusGrant.wallet_id)
            .where(BonusGrant.coins_remaining > 0, BonusGrant.expires_at <= now)
            .group_by(BonusGrant.wallet_id)
            .limit(limit)
        ).all()
    total = 0
    for wallet_id in wallet_ids:
        try:
            with SessionLocal() as db:
                wallet = db.scalar(select(Wallet).where(Wallet.id == wallet_id).with_for_update(skip_locked=True))
                if wallet is None:
                    continue
                total += expire_promo_coins_locked(db, wallet, now)
                db.commit()
        except Exception:
            logger.exception("Promotional coin expiry failed for wallet %s", wallet_id)
    return total


def retry_registration_bonuses(now: datetime | None = None) -> int:
    """Retry registration bonuses that failed during sign-in; returns bonuses credited."""
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        user_ids = pending_bonus_user_ids(db, now)
    credited = 0
    for user_id in user_ids:
        with SessionLocal() as db:
            if process_registration_bonus(db, user_id) is not None:
                credited += 1
    return credited


def run_referral_sweeps(now: datetime | None = None) -> dict:
    """Referral housekeeping; each step commits on its own."""
    now = now or datetime.now(timezone.utc)
    result = {"qualified": 0, "campaign_registrations_qualified": 0, "expired": 0, "ip_hashes_purged": 0}
    for key, step in (
        ("qualified", referral_service.qualify_first_purchases),
        ("campaign_registrations_qualified", referral_service.qualify_campaign_registrations),
        ("expired", referral_service.expire_stale_referrals),
        ("ip_hashes_purged", referral_service.purge_ip_hashes),
    ):
        try:
            with SessionLocal() as db:
                result[key] = step(db, now)
                db.commit()
        except Exception:
            logger.exception("Referral sweep %s failed", key)
    return result


def run_generation_pass(now: datetime | None = None, batch_size: int | None = None) -> dict:
    """One full pass over eligible users if this worker wins the claim."""
    now = now or datetime.now(timezone.utc)
    batch_size = batch_size or settings.OFFER_GENERATION_BATCH_SIZE
    with SessionLocal() as db:
        claimed = claim_generation_run(db, now)
        db.commit()
    if not claimed:
        return {"claimed": False}

    stats = {"claimed": True, "users": 0, "generated": 0, "errors": 0}
    with SessionLocal() as db:
        platform = build_platform_stats(db, now)
    after = None
    while True:
        with SessionLocal() as db:
            user_ids = eligible_user_ids(db, after, batch_size, now)
        if not user_ids:
            break
        for user_id in user_ids:
            stats["users"] += 1
            try:
                with SessionLocal() as db:
                    user = db.get(User, user_id)
                    if user is None:
                        continue
                    result = PersonalizedOfferService(db, datetime.now(timezone.utc)).generate_for_user(user, platform)
                    db.commit()
                    if result.offer is not None:
                        stats["generated"] += 1
            except Exception:
                stats["errors"] += 1
                logger.exception("Offer generation failed for user %s", user_id)
        after = user_ids[-1]

    with SessionLocal() as db:
        finish_generation_run(db, datetime.now(timezone.utc))
        db.commit()
    logger.info(
        "Offer generation pass done users=%d generated=%d errors=%d",
        stats["users"], stats["generated"], stats["errors"],
    )
    return stats


def tick() -> None:
    expired = expire_offers()
    if expired:
        logger.info("Expired %d personalized offers", expired)
    retried = retry_registration_bonuses()
    if retried:
        logger.info("Credited %d pending registration bonuses", retried)
    promo_expired = expire_promo_coins()
    if promo_expired:
        logger.info("Expired %d promotional coins", promo_expired)
    referrals = run_referral_sweeps()
    if any(referrals.values()):
        logger.info("Referral sweeps: %s", referrals)
    run_generation_pass()


async def run() -> None:
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:
            logger.exception("Offer worker tick failed")
        await asyncio.sleep(settings.OFFER_WORKER_POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
