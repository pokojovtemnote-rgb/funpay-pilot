import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core import database
from app.core.config import get_settings
from app.core.models import ActivityLog, ChatThread, FpAccount, Lot, Order, PriceRule
from app.core.scheduler import SchedulerService
from app.core.security import decrypt_golden_key, decrypt_proxy
from app.funpay.client import FunPayClient
from app.funpay.parsers import FunPayProfile, FunPayLot, parse_seller_lots
from app.main import app

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def panel(monkeypatch, panel_auth):
    engine = database.create_engine("sqlite+aiosqlite:///:memory:")
    await database.init_db(engine)
    factory = database.create_session_factory(engine)
    monkeypatch.setattr(database, "_session_factory", factory)
    monkeypatch.setattr(get_settings(), "app_secret_key", secrets.token_hex())

    monkeypatch.setattr(app.state, "scheduler", SchedulerService(factory), raising=False)

    async def verify(client):
        client.user_id = "101"
        return FunPayProfile("101", "Seller", 0, "ru", "", 0, 0)

    monkeypatch.setattr(FunPayClient, "verify_and_get_profile", verify)
    monkeypatch.setattr(FunPayClient, "_request", AsyncMock(side_effect=AssertionError("Network disabled")))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     auth=panel_auth) as c:
            yield c, factory
    finally:
        await engine.dispose()


async def connect(c):
    key = secrets.token_hex()
    proxy = "http://localhost:8123"
    response = await c.post("/api/account/connect", json={
        "golden_key": key, "user_agent": "", "proxy_url": proxy})
    assert response.status_code == 200 and key not in response.text
    return key, proxy


async def test_dashboard(panel):
    c, _ = panel
    r = await c.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "FunPay Pilot" in r.text and "Аналитика" in r.text
    for asset in ("pilot.css", "pilot.js"):
        assert (await c.get("/static/"+asset)).status_code == 200
    assert (await c.post("/api/scheduler/pause", headers={"Origin":"https://foreign.invalid"})).status_code == 403


async def test_encrypted_profile(panel):
    c, factory = panel
    await connect(c)
    key, proxy = await connect(c)
    r = await c.get("/api/account")
    assert r.json()["golden_key"] == "****" + key[-4:]
    assert key not in r.text and proxy not in r.text and r.json()["has_proxy"]
    async with factory() as db:
        account = (await db.scalars(select(FpAccount))).one()
        assert account.golden_key_enc != key and decrypt_golden_key(account.golden_key_enc) == key
        assert account.proxy_url != proxy and decrypt_proxy(account.proxy_url) == proxy
        assert "Chrome" in account.user_agent
    invalid = await c.post("/api/account/connect", json={"golden_key":key, "user_agent":"bad\nua"})
    assert invalid.status_code == 422 and key not in invalid.text


async def test_lot_sync_patch_and_modes(panel, monkeypatch):
    c, factory = panel
    await connect(c)
    html = """<div class="offer-list"><a href="/lots/99/">Game</a>
        <a class="tc-item" href="/lots/offer?id=15"><div class="tc-desc-text">Game EU</div>
        <div class="tc-price">150 ₽</div></a></div>"""

    async def seller(client):
        await client.verify_and_get_profile()
        return parse_seller_lots(html)

    monkeypatch.setattr(FunPayClient, "get_seller_lots", seller)
    assert (await c.post("/api/account/sync-lots")).json()["created"] == 1
    lot = (await c.get("/api/lots")).json()[0]
    assert not lot["price_rule"]["enabled"]
    patch = {"cost_price":5000, "min_price":7000, "max_price":20000, "step_rub":100,
             "include_keywords":["Game"], "enabled":True, "dry_run":True}
    assert (await c.patch("/api/lots/1", json=patch)).status_code == 200
    assert (await c.patch("/api/lots/1", json={"min_price":30000})).status_code == 422
    html = html.replace("150", "155").replace("EU", "US")
    assert (await c.post("/api/account/sync-lots")).json()["updated"] == 1
    async with factory() as db:
        lot = await db.get(Lot, 1)
        rule = await db.scalar(select(PriceRule))
        assert (lot.cost_price, lot.current_price, lot.title) == (5000, 15500, "Game US")
        assert (rule.min_price, rule.max_price) == (7000, 20000)
    monkeypatch.setattr(FunPayClient, "offer_price", AsyncMock(return_value=155))
    await c.patch("/api/lots/1", json={"marketplace_fee_percent": 0})
    change = AsyncMock()
    monkeypatch.setattr(FunPayClient, "update_lot_price", change)
    monkeypatch.setattr(FunPayClient, "get_subcategory_lots", AsyncMock(
        return_value=[FunPayLot("20","other","200","Game US",120,True)]))
    for global_mode, local_mode in [(True,False),(False,True),(False,False)]:
        await c.patch("/api/scheduler/dry-run", json={"dry_run":global_mode})
        await c.patch("/api/lots/1", json={"dry_run":local_mode})
        result = (await c.post("/api/repricer/run-now")).json()
        assert result["checked"] == 1
        assert result["updated"] == int(not (global_mode or local_mode))
        assert change.await_count == result["updated"]


async def test_rules_and_logs(panel):
    c, factory = panel
    await connect(c)
    data = {"trigger_keywords":["товар"], "response_text":"Есть", "cooldown_sec":60}
    r = await c.post("/api/autoreplies", json=data)
    assert r.status_code == 201
    path = "/api/autoreplies/" + str(r.json()["id"])
    assert (await c.patch(path, json={"enabled":False})).json()["enabled"] is False
    assert (await c.get("/api/autoreplies")).json()[0]["cooldown_sec"] == 60
    assert (await c.delete(path)).status_code == 204
    assert not (await c.get("/api/autoreplies")).json()
    async with factory() as db:
        db.add(ActivityLog(account_id=1, event_type="test", level="ERROR", message="test"))
        await db.commit()
    assert (await c.get("/api/logs?level=info")).json() == {"items":[], "unread_count":1}
    assert (await c.post("/api/logs/read-all")).status_code == 200
    assert (await c.get("/api/logs")).json()["items"][0]["is_read"]


async def test_orders_and_chat(panel, monkeypatch):
    c, factory = panel
    await connect(c)
    async with factory() as db:
        db.add(Order(account_id=1, fp_order_id="A", seller_payout=800, cost_snapshot=300, status="closed"))
        db.add(ChatThread(account_id=1, chat_id="2", node="2", buyer_username="Buyer"))
        await db.commit()
    assert (await c.get("/api/orders")).json()[0]["net_profit"] == 500
    for period in ("today","7d","30d","all"):
        data = (await c.get("/api/analytics/summary?period="+period)).json()
        assert data["daily"][0]["net_profit"] == data["net_profit"] == 500
    assert (await c.get("/api/chats")).json()[0]["buyer_username"] == "Buyer"
    monkeypatch.setattr(FunPayClient,"send_chat_message",AsyncMock())
    monkeypatch.setattr(app.state,"chat_service",app.state.scheduler.chat_service,raising=False)
    assert (await c.post("/api/chats/1/reply",json={"text":"Ответ"})).status_code == 200
    assert (await c.get("/api/chats/1/messages")).json()[0]["text"] == "Ответ"


async def test_secret_errors_and_auth_pause(panel, monkeypatch, caplog):
    from app.funpay.exceptions import FunPayAuthError
    from app.web.api import Connection

    c, factory = panel
    key, proxy = await connect(c)
    payload = {"golden_key": key, "proxy_url": proxy}
    failure = RuntimeError(key + proxy)
    monkeypatch.setattr(FunPayClient, "verify_and_get_profile", AsyncMock(side_effect=failure))
    bad = await c.post("/api/account/connect", json=payload)
    assert bad.status_code == 500
    invalid = await c.post("/api/account/connect", json={**payload, "extra":key})
    assert invalid.status_code == 422
    service = app.state.scheduler
    monkeypatch.setattr(app.state, "chat_service", service.chat_service, raising=False)
    monkeypatch.setattr(service.chat_service, "send_reply", AsyncMock(side_effect=ValueError(key+proxy)))
    reply = await c.post("/api/chats/1/reply", json={"text":"hello"})
    assert reply.status_code == 422
    await service._write_error_log("chat", 1, FunPayAuthError(key+proxy))
    async with factory() as session:
        account = await session.get(FpAccount, 1)
        assert not account.is_active
        log = await session.scalar(select(ActivityLog))
    model = Connection(**payload)
    surface = (repr(model), model.model_dump_json(), bad.text, invalid.text, reply.text,
               caplog.text, str(log.details), log.reason, (await c.get("/api/logs")).text)
    assert all(key not in s and proxy not in s for s in surface)
