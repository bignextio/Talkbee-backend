
FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    gcc \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz-subset0 \
    fontconfig \
    fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && python -m pip check

COPY . .

EXPOSE 8000

CMD ["bash", "-c", "alembic upgrade head || exit $?; \
if [ \"$WALLET_INVOICE_STORAGE_PROVIDER\" = local ] && [ -n \"$WALLET_INVOICE_STORAGE_ROOT\" ]; then mkdir -p \"$WALLET_INVOICE_STORAGE_ROOT\" && chmod 700 \"$WALLET_INVOICE_STORAGE_ROOT\" || exit $?; fi; \
python -m app.workers.call_billing_worker & billing_pid=$!; \
python -m app.workers.outbox_worker & outbox_pid=$!; \
python -m app.workers.call_timeout_worker & timeout_pid=$!; \
python -m app.workers.offer_worker & offer_pid=$!; \
python -m app.workers.account_deletion_worker & deletion_pid=$!; \
python -m app.workers.account_deletion_email_worker & deletion_email_pid=$!; \
python -m app.workers.wallet_invoice_workers & invoice_pid=$!; \
uvicorn app.main:app --host 0.0.0.0 --port 8000 & api_pid=$!; \
pids=($billing_pid $outbox_pid $timeout_pid $offer_pid $deletion_pid $deletion_email_pid $invoice_pid $api_pid); \
cleanup() { trap - EXIT; kill -TERM \"${pids[@]}\" 2>/dev/null || true; for pid in \"${pids[@]}\"; do wait \"$pid\" 2>/dev/null || true; done; }; \
trap cleanup EXIT; trap 'exit 143' TERM; trap 'exit 130' INT; \
wait -n \"${pids[@]}\"; status=$?; exit \"$status\""]
