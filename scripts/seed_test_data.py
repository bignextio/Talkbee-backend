
"""Seed sample users, hosts and wallets for local TalkBee testing."""

import argparse

from sqlalchemy import select, text

from app.core.database import SessionLocal, engine
from app.models import User, Host, Wallet
from app.services.wallet_service import change_wallet_balance


ALLOWED_DATABASE = "talkbee_i18n_dev"
EXPECTED_REVISION = "22a8c1ad9a59"

LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

BALANCES = [
    0, 10, 50, 100, 500,
    1000, 0, 200, 300, 500,
    100, 200, 300, 400, 500,
    600, 700, 800, 0, 0,
]


def seed_data(apply=False):
    if (
        engine.url.host not in {"localhost", "127.0.0.1"}
        or engine.url.database != ALLOWED_DATABASE
    ):
        raise RuntimeError(
            "Seeding is allowed only in the designated local database."
        )

    counts = {
        "users": 0,
        "hosts": 0,
        "wallets": 0,
        "funding_transactions": 0,
    }

    with SessionLocal() as db:
        try:
            revision = db.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()

            if revision != EXPECTED_REVISION:
                raise RuntimeError(
                    f"Unexpected database revision: {revision}"
                )

            for index in range(1, 21):
                email = (
                    f"talkbee.seed.{index:02d}@example.test"
                )

                user = db.scalar(
                    select(User).where(User.email == email)
                )

                if user is None:
                    user = User(
                        email=email,
                        name=f"Test User {index:02d}",
                        is_active=True,
                        preferred_language=LANGUAGES[
                            (index - 1) % len(LANGUAGES)
                        ],
                    )

                    db.add(user)
                    db.flush()
                    counts["users"] += 1

                if index > 10:
                    host = db.scalar(
                        select(Host).where(
                            Host.user_id == user.id
                        )
                    )

                    if host is None:
                        audio_enabled = (
                            11 <= index <= 13
                            or 17 <= index <= 19
                        )

                        video_enabled = 14 <= index <= 19

                        host = Host(
                            user_id=user.id,
                            display_name=f"Test Host {index - 10:02d}",
                            audio_enabled=audio_enabled,
                            video_enabled=video_enabled,
                            audio_coins_per_minute=(
                                10 + index
                                if audio_enabled
                                else None
                            ),
                            video_coins_per_minute=(
                                20 + index
                                if video_enabled
                                else None
                            ),
                            is_active=index != 20,
                        )

                        db.add(host)
                        db.flush()
                        counts["hosts"] += 1

                wallet = db.scalar(
                    select(Wallet).where(
                        Wallet.user_id == user.id
                    )
                )

                if wallet is None:
                    wallet = Wallet(
                        user_id=user.id,
                        balance_coins=0,
                    )

                    db.add(wallet)
                    db.flush()
                    counts["wallets"] += 1

                    amount = BALANCES[index - 1]

                    if amount > 0:
                        change_wallet_balance(
                            db=db,
                            user_id=user.id,
                            amount_coins=amount,
                            transaction_type="credit",
                            idempotency_key=(
                                f"talkbee-test-seed-v1:{user.id}"
                            ),
                            description="Initial test wallet funding",
                        )

                        counts["funding_transactions"] += 1

            if apply:
                db.commit()
                print("Seed data committed successfully.")
            else:
                db.rollback()
                print("Dry run successful. All changes rolled back.")

            print()
            print(f"Database: {engine.url.database}")

            for name, count in counts.items():
                print(f"{name}: {count}")

        except Exception:
            db.rollback()
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Seed local TalkBee test data."
    )

    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit seed data instead of rolling back.",
    )

    args = parser.parse_args()

    seed_data(apply=args.apply)
