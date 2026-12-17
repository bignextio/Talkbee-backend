# User management migration startup failure

PR #82 merged user management and account deletion with Alembic merge revision
`61606e2aa79a`. A merge revision joins the history; it does not reconcile DDL
from its two branches.

`cb113225e33f` unconditionally added `users.deleted_at`. The account deletion
branch (`43c4246db0d1`) also adds that column, but already checks for its
existence. The original, superseded `20261216_0002` also added it. Thus an
account-deletion-first database, including a previously deployed legacy schema,
fails when user management is applied. Fresh installs can also encounter the
collision depending on the migration traversal order.

The Docker entrypoint runs `alembic upgrade head` before starting the API and
workers and exits if it fails. This explains why the reported migration error
prevents the server from starting. Production's exact revision and schema must
still be inspected through its deployment connection; local tests do not
establish the live server state.

## Fix

All five additions in `cb113225e33f` use Alembic's `if_not_exists=True`
(supported by the pinned Alembic 1.17.2), producing PostgreSQL
`ADD COLUMN IF NOT EXISTS`. This preserves existing columns and values and adds
missing fields with the model's types, nullability and defaults. Existing
definitions are left intact; unexpected type drift needs separate review.

The fix belongs in the failing revision: adding a later revision would not help
databases that cannot get past this one. Revision IDs and parent relationships
are unchanged. Both branches retain the shared `deleted_at` on downgrade so
that rolling back either feature does not remove another feature's field or
the deletion history. Other fields retain their existing downgrade behavior.

The five affected model definitions are `phone varchar(32)`, nullable
`last_login_at`, `blocked_at` and `deleted_at` timestamps with time zone, and
non-null integer `token_version` with default `0`. The earlier migration
history was reviewed for overlapping additions. `deleted_at` is the overlapping
column; the other four fields are guarded against existing-schema conflicts
as well. The account deletion migration already guards its seven columns,
checks and index. Legacy deletion columns and tables are left in place.

## Verification

Run from the backend root with a localhost PostgreSQL URL for a role with
CREATEDB permission:

```powershell
$env:MIGRATIONS_TEST_DATABASE_URL = '<local PostgreSQL SQLAlchemy URL>'
python -m pytest -p no:cacheprovider tests/test_user_management_migrations_postgres.py -q
```

The tests generate and remove their own disposable databases. They exercise:

- Base-to-head upgrades and both branch orders.
- Each pre-existing user management field, and all five together, with retained
  rows and non-default values.
- The superseded account deletion column layout with retained deletion metadata.
- Downgrade and re-upgrade of either branch while retaining `deleted_at`.
- Repeated `alembic upgrade head`, the final revision, and affected model types,
  timezone handling, nullability and defaults.

Local results on December 17, 2026: all 12 migration integration tests passed
on PostgreSQL 18 (115.94 seconds). The existing admin user, account status and
health suites also passed (44 tests). `git diff --check` passed. No production
database was modified or directly inspected during this verification.

## Deployment verification

Use `scripts/audit_user_management_schema.sql` with the deployment's database
connection to inspect revision IDs, column definitions, checks and indexes
without changing schema or returning user records. After deploying this fix,
run `alembic upgrade head` through the existing deployment process. Confirm
`alembic current` reports `61606e2aa79a (head)` and the API health check passes.
Do not drop `deleted_at`, stamp past the failing migration, or reset the database.
