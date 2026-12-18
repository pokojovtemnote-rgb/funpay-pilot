import base64
import secrets
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from dotenv import dotenv_values

from app.core import paths
from app.funpay.client import FunPayClient
from app.funpay.exceptions import FunPayRequestError
from app.funpay.probe import LiveProbe
from app.launcher import bind_dashboard, bootstrap
from tests.test_funpay_client import RecordingLimiter, fixture_html, html_response
from tests.test_stage3 import panel
from tests.test_stage4 import login, market


def test_resource_paths(tmp_path):
    root = Path(__file__).resolve().parents[1]
    assert paths.directories() == (root, root)
    bundle = tmp_path / "bundle"
    frozen = SimpleNamespace(frozen=True, _MEIPASS=str(bundle),
                             executable=str(tmp_path / "FunPayPilot.exe"))
    assert paths.directories(frozen) == (bundle, tmp_path)


@pytest.mark.asyncio
async def test_bootstrap_once(tmp_path):
    assert await bootstrap(tmp_path)
    env = dotenv_values(tmp_path / ".env")
    assert len(base64.urlsafe_b64decode(env["APP_SECRET_KEY"] + "=")) == 32
    assert "DASHBOARD_PASSWORD" not in env
    assert not (tmp_path / "CREDENTIALS.txt").exists()
    assert not await bootstrap(tmp_path)
    assert dotenv_values(tmp_path / ".env") == env


def test_busy_port():
    with socket.socket() as busy:
        try:
            busy.bind(("127.0.0.1", 8000))
            busy.listen()
        except OSError:
            pass  # Already occupied by another application.
        with bind_dashboard() as selected:
            host, port = selected.getsockname()
            assert host == "127.0.0.1" and 8001 <= port <= 8020


def pages():
    seller = ('<div class="offer-list"><a href="/lots/146/">Game</a>'
              '<a class="tc-item" data-id="61000001"><div class="tc-desc">Item</div>'
              '<div class="tc-price">99.50</div></a></div>')
    return [fixture_html("home.html"), seller, fixture_html("offer_edit.html"),
            fixture_html("lots.html").replace('data-s="99.5"', 'data-s="119.4"'),
            fixture_html("orders_trade.html") + '<input name="continue" value="more">',
            '<a class="contact-item" data-id="1"></a>']


@pytest.mark.asyncio
async def test_probe_reads_six_pages(tmp_path):
    limiter = RecordingLimiter()
    html = pages()
    seen = []

    def request(req):
        assert req.method == "GET"
        seen.append(req.url.path)
        return html_response(html.pop(0))

    async with FunPayClient(secrets.token_hex(), "test", rate_limiter=limiter,
                            transport=httpx.MockTransport(request)) as client:
        report = await LiveProbe(client, tmp_path).run()
        assert client.probe_html is None
        client.probe_mode = True
        with pytest.raises(FunPayRequestError):
            await client._request("POST", "/lots/offerSave")
    assert len(seen) == limiter.limit_calls == 6
    assert seen[2:] == ["/lots/offerEdit", "/lots/146/", "/orders/trade", "/chat/"]
    assert [s["status"] for s in report["steps"]] == ["ok"] * 6
    assert report["steps"][3]["multiplier"] == 1.2
    assert all(s["elapsed_ms"] >= 0 and s["count"] > 0 for s in report["steps"])
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_probe_diagnostic_never_copies_data(tmp_path):
    html = pages()
    marker = secrets.token_hex()
    html[2] = f"""<body data-app-data="{marker}"><!--PHPSESSID={marker}-->
    <form action="/{marker}"><input name="csrf_token" value="{marker}">
    <input type="password" value="{marker}"><input name="golden_key" value="{marker}">
    <textarea>private message {marker}</textarea><span class="balance">123456.78</span>
    <div class="contact-item-message {marker}">secret@invalid.example</div>
    <script>window.secret="{marker}"</script></form></body>"""
    async with FunPayClient(secrets.token_hex(), "test", rate_limiter=RecordingLimiter(),
                            transport=httpx.MockTransport(lambda req: html_response(html.pop(0)))) as client:
        report = await LiveProbe(client, tmp_path).run()
    failed = report["steps"][2]
    assert failed["status"] == "error" and failed["message"] == "Missing or ambiguous offer form"
    assert report["steps"][3]["status"] == "warning"
    assert report["steps"][5]["status"] == "ok"
    dump = (tmp_path / failed["snapshot"]).read_text(encoding="utf-8")
    assert "contact-item-message" in dump and "<form" in dump
    for value in (marker, "golden_key", "PHPSESSID", "csrf", "password", "private message",
                  "secret@", "123456.78", "script", "balance"):
        assert value not in dump and value not in str(report)


@pytest.mark.asyncio
async def test_probe_stop_on_auth(tmp_path):
    calls = []

    def request(req):
        calls.append(req.method)
        return html_response("", status_code=403)

    async with FunPayClient(secrets.token_hex(), "test", rate_limiter=RecordingLimiter(),
                            transport=httpx.MockTransport(request)) as client:
        steps = (await LiveProbe(client, tmp_path).run())["steps"]
    assert calls == ["GET"]
    assert [s["status"] for s in steps] == ["error"] + ["warning"] * 5


@pytest.mark.asyncio
async def test_probe_route(panel, market, monkeypatch):
    web, _ = panel
    assert (await web.post("/api/account/live-probe")).status_code == 409
    await login(web)
    monkeypatch.setattr(FunPayClient, "offer_price", AsyncMock(return_value=100))
    monkeypatch.setattr(FunPayClient, "get_subcategory_lots", AsyncMock(return_value=[]))
    result = await web.post("/api/account/live-probe")
    assert len(result.json()["steps"]) == 6
    assert result.json()["steps"][3]["status"] == "warning"
    market["send_chat_message"].assert_not_awaited()
    assert "Проверить совместимость" in (await web.get("/")).text


@pytest.mark.asyncio
async def test_probe_requires_hidden_metadata(tmp_path):
    html = pages()
    html[2] = html[2].replace('type="hidden"', 'type="text"')
    async with FunPayClient(secrets.token_hex(), "test", rate_limiter=RecordingLimiter(),
                            transport=httpx.MockTransport(lambda req: html_response(html.pop(0)))) as client:
        steps = (await LiveProbe(client, tmp_path).run())["steps"]
    assert steps[2]["status"] == "error"
    assert "Missing hidden offer field" in steps[2]["message"]


@pytest.mark.asyncio
async def test_relative_database_ignores_working_directory(tmp_path, monkeypatch):
    from app.core import database

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    engine = database.create_engine("sqlite+aiosqlite:///./pilot.db")
    try:
        assert Path(engine.url.database) == tmp_path / "pilot.db"
        await database.init_db(engine)
        assert (tmp_path / "pilot.db").is_file()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_desktop_no_login_with_existing_config(panel, monkeypatch):
    from app.main import app

    monkeypatch.setattr(app.state, "desktop_port", 8001, raising=False)
    url = "http://127.0.0.1:8001"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url) as web:
        for path in ("/", "/api/account", "/static/automation.js"):
            response = await web.get(path)
            assert response.status_code == 200 and "www-authenticate" not in response.headers
        assert (await web.get("/", headers={"Host": "example.org"})).status_code == 403
        assert (await web.get("/", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        path = "/api/scheduler/pause"
        assert (await web.post(path, headers={"Origin":"https://example.org"})).status_code == 403
        assert (await web.post(path)).status_code == 403
        assert (await web.post(path, headers={"Origin":url})).status_code == 200
    remote = httpx.ASGITransport(app=app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=remote, base_url=url) as web:
        assert (await web.get("/")).status_code == 403
