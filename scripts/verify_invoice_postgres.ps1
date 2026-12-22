$ErrorActionPreference = "Stop"
$names = @("DATABASE_URL","CALLS_TEST_DATABASE_URL","MIGRATIONS_TEST_DATABASE_URL","JWT_SECRET_KEY","JWT_ISSUER","JWT_AUDIENCE","JWT_ACCESS_TOKEN_EXPIRE_MINUTES","JWT_REFRESH_TOKEN_EXPIRE_DAYS","WALLET_INVOICE_ISSUANCE_ENABLED","WALLET_INVOICE_RENDER_ENABLED","WALLET_INVOICE_DOWNLOAD_ENABLED","WALLET_INVOICE_EMAIL_ENABLED")
$saved = @{}
foreach ($name in $names) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, "Process") }
try {
    $password = $pgPassword
    if ([string]::IsNullOrWhiteSpace($password)) { throw "pgPassword is not set" }
    $encoded = [Uri]::EscapeDataString($password)
    $baseUrl = "postgresql+psycopg://invoice_test:$encoded@127.0.0.1:55432"
    $env:JWT_SECRET_KEY = ([Guid]::NewGuid().ToString("N") + [Guid]::NewGuid().ToString("N"))
    $env:JWT_ISSUER = "invoice-verify"; $env:JWT_AUDIENCE = "invoice-verify"
    $env:JWT_ACCESS_TOKEN_EXPIRE_MINUTES = "15"; $env:JWT_REFRESH_TOKEN_EXPIRE_DAYS = "7"
    $env:WALLET_INVOICE_ISSUANCE_ENABLED = "False"; $env:WALLET_INVOICE_RENDER_ENABLED = "False"
    $env:WALLET_INVOICE_DOWNLOAD_ENABLED = "False"; $env:WALLET_INVOICE_EMAIL_ENABLED = "False"
    $env:DATABASE_URL = "$baseUrl/invoice_verify"
    @'
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from app.core.config import settings
url = make_url(os.environ["DATABASE_URL"])
if (url.host,url.port,url.database,url.username) != ("127.0.0.1",55432,"invoice_verify","invoice_test"): raise SystemExit("unexpected client target")
if any((settings.WALLET_INVOICE_ISSUANCE_ENABLED,settings.WALLET_INVOICE_RENDER_ENABLED,settings.WALLET_INVOICE_DOWNLOAD_ENABLED,settings.WALLET_INVOICE_EMAIL_ENABLED)): raise SystemExit("invoice flags must remain disabled")
engine=create_engine(url,hide_parameters=True)
with engine.connect() as c:
 row=c.execute(text("select current_database(), inet_server_port(), current_user")).one(); print("verified primary target:",row[0],row[1],row[2])
 if row != ("invoice_verify",5432,"invoice_test"): raise SystemExit("unexpected server identity")
'@ | .\.venv\Scripts\python.exe -B -
    if ($LASTEXITCODE -ne 0) { throw "primary identity verification failed" }
    & .\.venv\Scripts\python.exe -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "primary Alembic migration failed" }
    @'
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
url=make_url(os.environ["DATABASE_URL"]); engine=create_engine(url.set(database="invoice_verify"),isolation_level="AUTOCOMMIT",hide_parameters=True)
with engine.connect() as c:
 exists=c.scalar(text("select 1 from pg_database where datname='invoice_verify_test'"))
 if not exists: c.execute(text("create database invoice_verify_test"))
print("verified disposable test database: invoice_verify_test")
'@ | .\.venv\Scripts\python.exe -B -
    if ($LASTEXITCODE -ne 0) { throw "could not create or verify invoice_verify_test" }
    $testUrl="$baseUrl/invoice_verify_test"; $env:DATABASE_URL=$testUrl; $env:MIGRATIONS_TEST_DATABASE_URL=$testUrl
    & .\.venv\Scripts\python.exe -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "test database Alembic migration failed" }
    $workerUrl="$baseUrl/talkbee_email_worker_test"
    @'
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
url=make_url(os.environ["DATABASE_URL"]); engine=create_engine(url.set(database="invoice_verify"),isolation_level="AUTOCOMMIT",hide_parameters=True)
with engine.connect() as c:
 if not c.scalar(text("select 1 from pg_database where datname='talkbee_email_worker_test'")):
  c.execute(text("create database talkbee_email_worker_test"))
print("verified disposable worker database: talkbee_email_worker_test")
'@ | .\.venv\Scripts\python.exe -B -
    if ($LASTEXITCODE -ne 0) { throw "could not create or verify worker test database" }
    $env:CALLS_TEST_DATABASE_URL=$workerUrl
    $env:DATABASE_URL=$workerUrl
    & .\.venv\Scripts\python.exe -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "worker test database Alembic migration failed" }
    $pgFiles=@("tests/test_wallet_invoice_migrations_postgres.py","tests/test_wallet_invoice_models_postgres.py","tests/test_wallet_invoice_intent_postgres.py","tests/test_wallet_invoice_numbering_postgres.py","tests/test_wallet_invoice_finalization_postgres.py","tests/test_wallet_invoice_issuance_worker_postgres.py","tests/test_wallet_invoice_pdf_staging_postgres.py","tests/test_wallet_invoice_outbox_postgres.py","tests/test_wallet_invoice_presentation_postgres.py")
    & .\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q --tb=long @pgFiles
    if ($LASTEXITCODE -ne 0) { throw "invoice PostgreSQL integration tests failed" }
} finally {
    foreach ($name in $names) { if ($null -eq $saved[$name]) { [Environment]::SetEnvironmentVariable($name,$null,"Process") } else { [Environment]::SetEnvironmentVariable($name,$saved[$name],"Process") } }
}
