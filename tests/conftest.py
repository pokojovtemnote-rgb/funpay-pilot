import secrets

import pytest

from app.core.config import get_settings


@pytest.fixture
def panel_auth(monkeypatch):
    password = secrets.token_urlsafe()
    monkeypatch.setattr(get_settings(), "dashboard_password", password)
    return ("admin", password)


@pytest.fixture(autouse=True)
def prevent_external_http(monkeypatch):
    import httpx

    async def reject(*args, **kwargs):
        raise AssertionError("External HTTP is disabled in tests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)
