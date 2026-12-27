from datetime import date, datetime

import pytest

import recgov
from clients.recreation_client import RecreationClient


@pytest.fixture(autouse=True)
def isolate_recgov(monkeypatch):
    """No real S3, request spacing, quiet hours, moving "today" or state shared between tests."""
    monkeypatch.setattr(recgov, "today", lambda: date(2026, 1, 1))
    monkeypatch.setattr(recgov, "now", lambda: datetime(2026, 1, 1, 12, tzinfo=recgov.PACIFIC))
    monkeypatch.setattr(recgov, "_read", lambda key: None)
    monkeypatch.setattr(recgov, "_write", lambda key, value: None)
    monkeypatch.setattr(recgov, "SPACING", (0, 0))
    monkeypatch.setattr(recgov, "is_quiet_hours", lambda moment=None: False)
    monkeypatch.setattr(recgov, "_next_request_at", 0.0)
    monkeypatch.setattr(recgov, "_backoff", {})
    recgov.begin()
    RecreationClient.clear_cache()
    yield
    recgov.begin()
    RecreationClient.clear_cache()
