"""Pytest config — make `backend/` importable and stub heavy deps."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Make `backend/` the import root so `from services.x` works.
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

# Provide harmless env defaults so config.Settings doesn't error out at import.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("LEGACY_MODE", "true")
os.environ.setdefault("LEGACY_USER_EMAIL", "test@example.com")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_marketdata_token(monkeypatch):
    """No test reaches MarketData: the token is cleared and the backend's process-wide on-demand feed
    (utils/marketdata_options.py) is reset around every test. Tests that need it install a fake-fetch feed."""
    monkeypatch.delenv("MARKETDATA_TOKEN", raising=False)
    try:
        from utils import marketdata_options as mdo
    except Exception:  # noqa: BLE001 - a test module that never imports the backend's config
        yield
        return
    mdo.set_feed(None)
    yield
    mdo.set_feed(None)
