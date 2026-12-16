"""Daily purge of deleted accounts; run with ``python -m app.workers.account_purge_worker``.

Anonymises accounts whose retention period has ended (purge_after) unless
they are on legal hold. Runs at start-up and then every
ACCOUNT_PURGE_POLL_SECONDS (a day by default). Rows are claimed with
SKIP LOCKED, so several instances can run at once.
"""

import asyncio
import logging

from app.core.config import settings
from app.core.database import SessionLocal
from app.services.account_deletion_service import purge_due_accounts

logger = logging.getLogger(__name__)

BATCH_SIZE = 100


def purge_once() -> int:
    """Purge every due account, one committed batch at a time."""
    total = 0
    while True:
        db = SessionLocal()
        try:
            purged = purge_due_accounts(db, limit=BATCH_SIZE)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
        total += purged
        if purged < BATCH_SIZE:
            return total


async def run() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("Account purge worker started (every %ss)", settings.ACCOUNT_PURGE_POLL_SECONDS)
    while True:
        try:
            purged = await asyncio.to_thread(purge_once)
            if purged:
                logger.info("Purged %d deleted accounts", purged)
        except Exception:  # noqa: BLE001 - keep the worker alive; retry next tick
            logger.exception("Account purge failed")
        await asyncio.sleep(settings.ACCOUNT_PURGE_POLL_SECONDS)


if __name__ == "__main__":
    asyncio.run(run())
