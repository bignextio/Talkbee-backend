"""Migrate a fresh disposable database and verify profile-related PostgreSQL APIs.

Run from the backend root: python scripts/verify_profile_postgres.py
DATABASE_URL (or .env) supplies connection credentials. The account needs
CREATEDB permission. The application database is never migrated or modified.
"""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


ROOT = Path(__file__).resolve().parents[1]
TESTS = [
    "tests/test_account_api.py",
    "tests/test_auth_dependencies_localization.py",
    "tests/test_openapi_documentation.py",
    "tests/test_google_auth.py",
    "tests/test_google_auth_localization.py",
    "tests/test_language_update_localization.py",
    "tests/test_refresh_localization.py",
    "tests/test_host_rating_api.py",
    "tests/test_host_ratings_postgres.py",
    "tests/test_coin_packages.py",
    "tests/test_referrals_postgres.py",
    "tests/test_host.py",
    "tests/test_host_availability.py",
    "tests/test_call_api.py",
    "tests/test_call_history.py",
]


def main():
    load_dotenv(ROOT / ".env")
    source = make_url(os.environ["DATABASE_URL"])
    if source.get_backend_name() != "postgresql":
        raise SystemExit("DATABASE_URL must use PostgreSQL")
    # This name is generated here, never supplied by the caller. Cleanup is
    # restricted to this exact name and only after CREATE DATABASE succeeds.
    name = f"talkbee_profile_{uuid4().hex}_test"
    target = source.set(database=name)
    admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
    created = False
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        created = True
        print(f"Created disposable database: {name}", flush=True)
        environment = os.environ.copy()
        environment["DATABASE_URL"] = target.render_as_string(hide_password=False)
        environment["CALLS_TEST_DATABASE_URL"] = environment["DATABASE_URL"]
        # Do not run fixed-name integration suites against inherited databases.
        environment.pop("I18N_TEST_DATABASE_URL", None)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       cwd=ROOT, env=environment, check=True)
        result = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                                 *TESTS, "-q"], cwd=ROOT, env=environment)
        return result.returncode
    finally:
        if created:
            assert name.startswith("talkbee_profile_") and name.endswith("_test")
            assert name != source.database
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
            print(f"Removed disposable database: {name}", flush=True)
        admin.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
