"""Shared pytest fixtures. No real network calls are made by any test."""

import sys
from pathlib import Path

import pytest

# Make the project modules importable without installation.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """Remove all project env vars and point DATA_DIR at a temp directory."""
    names = [
        "DINING_USERNAME",
        "DINING_PASSWORD",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_OWNER_ID",
        "TELEGRAM_WEBHOOK_SECRET",
        "ALLOW_INSECURE_WEBHOOK",
        "TELEGRAM_PROXY_URL",
        "TELEGRAM_API_BASE",
        "TELEGRAM_CONNECT_TIMEOUT",
        "TELEGRAM_READ_TIMEOUT",
        "TELEGRAM_MAX_ATTEMPTS",
        "WEBHOOK_BASE_URL",
        "WEBHOOK_HOST",
        "WEBHOOK_PORT",
        "WEBHOOK_PATH",
        "NGROK_DOMAIN",
        "NGROK_AUTHTOKEN",
        "NTFY_URL",
        "NTFY_TOPIC",
        "NTFY_TOKEN",
    ]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    return monkeypatch
