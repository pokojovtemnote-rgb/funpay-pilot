import secrets

import pytest

from app.core.config import get_settings


@pytest.fixture
def panel_auth(monkeypatch):
    password = secrets.token_urlsafe()
    monkeypatch.setattr(get_settings(), "dashboard_password", password)
    return ("admin", password)
