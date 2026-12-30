"""Shared pytest configuration and fixtures for persfin tests.

The os.environ lines are a safety net. All network calls are mocked, but code that
does reach ``get_settings()`` must not depend on the developer's own ``.env``.
"""

import os

os.environ.setdefault("APP_ID", "test-app-id")
os.environ.setdefault("PEM_FILE", "dummy.pem")


import pytest

from persfin.schemas.schemas import AccountIdentification, AccountRef

# ── Reusable model fixtures ───────────────────────────────────────────────────


@pytest.fixture()
def fake_account() -> AccountRef:
    """A minimal AccountRef with a known UID and IBAN."""
    return AccountRef(
        uid="uid-abc123",
        account_id=AccountIdentification(iban="NO1234567890123"),
    )
