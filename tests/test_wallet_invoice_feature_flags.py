"""Check configuration without loading any deployment .env file."""

import runpy
from pathlib import Path


def test_invoice_defaults_and_existing_settings(tmp_path, monkeypatch):
    config = Path(__file__).resolve().parents[1] / "app/core/config.py"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "synthetic-unused")
    keys = [f"WALLET_INVOICE_{name}_ENABLED" for name in ("ISSUANCE", "EMAIL", "DOWNLOAD", "RENDER")]
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    # Do not leave synthetic settings in the application module cache.
    Settings = runpy.run_path(str(config))["Settings"]

    settings = Settings(_env_file=None, OFFER_WORKER_POLL_SECONDS=75)
    assert settings.OFFER_WORKER_POLL_SECONDS == 75
    assert all(getattr(settings, key) is False for key in keys)
    monkeypatch.setenv(keys[-1], "true")
    settings = Settings(_env_file=None)
    assert settings.WALLET_INVOICE_RENDER_ENABLED
    assert all(getattr(settings, key) is False for key in keys[:-1])
