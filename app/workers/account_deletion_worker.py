
"""Automatically finalize expired account deletion requests."""

import asyncio
import logging

from app.core.database import SessionLocal
from app.services.account_deletion_service import (
    finalize_expired_accounts,
)


log = logging.getLogger(__name__)

SCAN_INTERVAL_SECONDS = 60
BATCH_SIZE = 50


def _finalize_batch() -> int:
    """Finalize one batch inside a database transaction."""

    with SessionLocal() as db:
        try:
            count = finalize_expired_accounts(
                db,
                batch_size=BATCH_SIZE,
            )

            db.commit()

            return count

        except Exception:
            db.rollback()
            raise


async def _run_cycle() -> int:
    """Process expired accounts in batches."""

    total = 0

    while True:
        count = await asyncio.to_thread(
            _finalize_batch
        )

        total += count

        if count < BATCH_SIZE:
            break

    return total


async def run() -> None:
    """Continuously check for expired accounts."""

    log.info("Account deletion worker started.")

    try:
        while True:
            try:
                count = await _run_cycle()

                if count:
                    log.info(
                        "Soft-deleted %s expired accounts.",
                        count,
                    )

            except Exception:
                log.error(
                    "Account deletion processing failed."
                )

            await asyncio.sleep(
                SCAN_INTERVAL_SECONDS
            )

    finally:
        log.info("Account deletion worker stopped.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    asyncio.run(run())
