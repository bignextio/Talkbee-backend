"""Expire and generate personalized coin offers; run with ``python -m app.workers.offer_worker``.

Each tick (OFFER_WORKER_POLL_SECONDS) expires overdue offers. Once per
``offer_settings.generation_interval_minutes`` one worker claims a generation
pass and analyzes eligible users in batches of OFFER_GENERATION_BATCH_SIZE,
one transaction per user. Caps, cooldowns and the open-offer unique index keep
it from creating duplicates even if passes overlap.
"""

import asyncio
import logging
from datetime import datetime, timezone

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.user import User
from app.services.offer_behavior_service import build_platform_stats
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
