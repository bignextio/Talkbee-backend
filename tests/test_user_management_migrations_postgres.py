"""Real Alembic upgrades in disposable local PostgreSQL databases.

Run with MIGRATIONS_TEST_DATABASE_URL pointing at localhost PostgreSQL using
a role with CREATEDB. Only generated talkbee_migrations_*_test databases are
modified; the database named in the URL is never migrated.
"""

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from alembic.script import ScriptDirectory

from app.models.user import User


ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("phone", "last_login_at", "blocked_at", "deleted_at", "token_version")
DEFINITIONS = {
    "phone": "varchar(32)",
    "last_login_at": "timestamp with time zone",
    "blocked_at": "timestamp with time zone",
    "deleted_at": "timestamp with time zone",
    "token_version": "integer NOT NULL DEFAULT 0",
}


@pytest.fixture
def migration_db():
    source = os.getenv("MIGRATIONS_TEST_DATABASE_URL")
    if not source:
        pytest.skip("MIGRATIONS_TEST_DATABASE_URL is not configured")
    source = make_url(source)
    if (
        source.get_backend_name() != "postgresql"
        or source.host not in {"localhost", "127.0.0.1", "::1"}
        or source.query
    ):
        pytest.fail("Migration tests require a local PostgreSQL URL without query options")

    name = f"talkbee_migrations_{uuid4().hex}_test"
    admin = sa.create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(source.set(database=name))
    created = False
    try:
        with admin.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        created = True
        environment = os.environ.copy()
        environment["DATABASE_URL"] = source.set(database=name).render_as_string(
            hide_password=False
        )

        def alembic(*args):
            result = subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                cwd=ROOT, env=environment, capture_output=True, text=True,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            return result.stdout + result.stderr

        yield engine, alembic
    finally:
        engine.dispose()
        if created:
            assert name.startswith("talkbee_migrations_") and name.endswith("_test")
            assert name != source.database
            with admin.connect() as connection:
                connection.execute(sa.text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def assert_head_and_models(engine, alembic):
    # Run the actual deployment command twice, including the no-op rerun.
    alembic("upgrade", "head")
    alembic("upgrade", "head")
    head = ScriptDirectory(str(ROOT / "migrations")).get_current_head()
    assert f"{head} (head)" in alembic("current")
    columns = {column["name"]: column for column in sa.inspect(engine).get_columns("users")}
    for name in FIELDS:
        actual = columns[name]
        expected = User.__table__.c[name]
        assert actual["nullable"] == expected.nullable
        assert str(actual["type"].compile(dialect=engine.dialect)) == str(
            expected.type.compile(dialect=engine.dialect)
        )
        if isinstance(expected.type, sa.DateTime):
            assert actual["type"].timezone is True
    assert columns["token_version"]["default"] == "0"


@pytest.mark.parametrize("starting_revision", [None, "20261218_0001", "d8420f61b2a1"])
def test_fresh_and_both_branch_orders(migration_db, starting_revision):
    engine, alembic = migration_db
    if starting_revision:
        alembic("upgrade", starting_revision)
    assert_head_and_models(engine, alembic)


@pytest.mark.parametrize("existing_fields", [(name,) for name in FIELDS] + [FIELDS])
def test_existing_fields_and_values_are_preserved(migration_db, existing_fields):
    engine, alembic = migration_db
    alembic("upgrade", "928cdba083bd")
    with engine.begin() as connection:
        for name in existing_fields:
            connection.execute(sa.text(f"ALTER TABLE users ADD COLUMN {name} {DEFINITIONS[name]}"))
        connection.execute(sa.text(
            "INSERT INTO users (id, email, is_active) "
            "VALUES ('11111111-1111-1111-1111-111111111111', 'migration@example.com', false)"
        ))
        values = {
            name: "'+123456789'" if name == "phone" else "7" if name == "token_version"
            else "'2026-12-01 12:00:00+00'"
            for name in existing_fields
        }
        connection.execute(sa.text("UPDATE users SET " + ", ".join(
            f"{name} = {value}" for name, value in values.items()
        )))
        before = connection.execute(sa.text(
            "SELECT " + ", ".join(existing_fields) + " FROM users"
        )).one()
    assert_head_and_models(engine, alembic)
    with engine.connect() as connection:
        after = connection.execute(sa.text(
            "SELECT " + ", ".join(existing_fields) + " FROM users"
        )).one()
        assert after == before
        assert connection.scalar(sa.text("SELECT count(*) FROM users")) == 1
        if "token_version" not in existing_fields:
            assert connection.scalar(sa.text("SELECT token_version FROM users")) == 0


def test_superseded_account_deletion_schema(migration_db):
    engine, alembic = migration_db
    alembic("upgrade", "20261216_0001")
    # The original 20261216_0002 (now a no-op) shipped these columns.
    with engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE users ADD COLUMN deleted_at timestamptz"))
        connection.execute(sa.text("ALTER TABLE users ADD COLUMN deletion_source varchar(20)"))
        connection.execute(sa.text("ALTER TABLE users ADD COLUMN purge_after timestamptz"))
        connection.execute(sa.text("ALTER TABLE users ADD COLUMN legal_hold boolean NOT NULL DEFAULT false"))
        connection.execute(sa.text(
            "INSERT INTO users (email, is_active, deleted_at, deletion_source, legal_hold) "
            "VALUES ('legacy@example.com', false, '2026-12-01 12:00:00+00', 'website', true)"
        ))
        before = connection.execute(sa.text("SELECT id, deleted_at, deletion_source, legal_hold FROM users")).one()
    alembic("stamp", "20261216_0002")
    assert_head_and_models(engine, alembic)
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT id, deleted_at, deletion_source, legal_hold FROM users")).one() == before


@pytest.mark.parametrize("revision,parent", [
    ("cb113225e33f", "928cdba083bd"),
    ("43c4246db0d1", "5f9dace3447a"),
])
def test_shared_deleted_at_survives_downgrade(migration_db, revision, parent):
    engine, alembic = migration_db
    alembic("upgrade", revision)
    with engine.begin() as connection:
        connection.execute(sa.text(
            "INSERT INTO users (email, is_active, deleted_at) "
            "VALUES ('retained@example.com', false, '2026-12-01 12:00:00+00')"
        ))
    alembic("downgrade", parent)
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT deleted_at IS NOT NULL FROM users")) is True
    assert_head_and_models(engine, alembic)
