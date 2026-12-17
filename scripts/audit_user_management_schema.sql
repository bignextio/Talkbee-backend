-- Read-only diagnostics. Run with the deployment's existing database connection.
-- No user records or credentials are returned.
BEGIN READ ONLY;

SELECT current_database() AS database_name, current_schema() AS schema_name;
SELECT version_num FROM alembic_version ORDER BY version_num;

SELECT column_name, data_type, character_maximum_length, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = current_schema() AND table_name = 'users'
  AND column_name IN (
    'phone', 'last_login_at', 'blocked_at', 'deleted_at', 'token_version',
    'is_deletion_requested', 'deletion_requested_at', 'scheduled_deletion_at',
    'deletion_reason', 'deletion_feedback', 'tokens_invalidated_at',
    'deletion_source', 'purge_after', 'legal_hold'
  )
ORDER BY column_name;

SELECT conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid = 'users'::regclass AND contype = 'c'
ORDER BY conname;

SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = current_schema() AND tablename = 'users'
ORDER BY indexname;

COMMIT;
