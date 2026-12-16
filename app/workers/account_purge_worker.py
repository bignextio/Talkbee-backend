"""Daily job: anonymise deleted accounts whose retention period has ended.

Run once a day, e.g. a Coolify scheduled task: ``python -m app.workers.account_purge_worker``.
"""

import logging

from app.core.database import SessionLocal
from app.services.account_deletion_service import purge_expired_accounts

logger = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    total = 0
    with SessionLocal() as db:
        while True:
            count = purge_expired_accounts(db)
            total += count
            if count == 0:
                break
    logger.info("Anonymised %d deleted accounts", total)


if __name__ == "__main__":
    main()
