"""v2 integration via the real dashboard routers and scheduler, with offline providers."""
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.core.models import FpAccount, Order, StockItem
from app.core.security import decrypt_golden_key, decrypt_secret
from app.funpay.ai_responder import AiResponder, AiUnavailable, HANDOFF
from app.funpay.client import FunPayClient
from app.funpay.exceptions import FunPayAuthError, FunPayBlockedError, FunPayParseError, FunPayRateLimitError
from app.funpay.parsers import (
    FunPayChatHistory, FunPayChatMessage, FunPayChatThread, FunPayLot, FunPayOrder, SellerLot,
)
from app.main import app
from tests.test_stage3 import panel  # noqa: F401 - isolated ASGI app, auth, DB, no network

pytestmark = pytest.mark.asyncio


def incoming(message_id, text):
    return FunPayChatMessage(message_id, "22", "7", "Buyer", text, "incoming", True, False)


@pytest.fixture
def market(monkeypatch):
    """Mutable FunPay responses shared by import, timer ticks and manual actions."""
    history = FunPayChatHistory("22", "Buyer", "7", [incoming("1", "Вчерашний вопрос")])
    data = {
        "get_seller_lots": [SellerLot("15", "99", "Game EU", 150, "42")],
        "get_sales_orders": [FunPayOrder("OLD", "Game EU", "Buyer", 140, "paid", buyer_paid=150)],
        "get_chat_threads": [FunPayChatThread("22", "33", "Buyer", "Вчерашний вопрос", True)],
        "get_chat_history": history,
        "send_chat_message": None,
    }
    methods = {name: AsyncMock(return_value=value) for name, value in data.items()}
    for name, method in methods.items():
        monkeypatch.setattr(FunPayClient, name, method)
    return methods


async def login(web, form="{}"):
    secret = secrets.token_urlsafe()
    response = await web.post("/api/account/connect", json={"golden_key": form.format(secret)})
    assert response.status_code == 200 and secret not in response.text
    assert response.json()["golden_key"] == "****" + secret[-4:]
    return secret, response.json()["sync"]


@pytest.mark.parametrize("form", [
    "  '{}' ", ' golden_key="{}" ', "golden_key = ' {} ' ;",
    'Cookie: PHPSESSID=other; golden_key="{}"; flags=1',
    "cookie: other_golden_key=wrong; golden_key={}",
])
async def test_connect_normalizes_and_populates_dashboard(panel, market, form):
    web, factory = panel
    secret, result = await login(web, form)
    assert (result["synced"], result["orders"], result["chats"], result["errors"]) == (1, 1, 1, [])
    async with factory() as db:
        account = await db.get(FpAccount, 1)
        assert decrypt_golden_key(account.golden_key_enc) == secret
    assert (await web.get("/api/lots")).json()[0]["fp_lot_id"] == "15"
    assert (await web.get("/api/orders")).json()[0]["lot_id"] == 1
    assert (await web.get("/api/chats/1/messages")).json()[0]["text"] == "Вчерашний вопрос"
    market["send_chat_message"].assert_not_awaited()


async def test_missing_or_duplicate_cookie_rejected_without_reflection(panel, market):
    web, _ = panel
    secret = secrets.token_hex()
    for header in ("Cookie: PHPSESSID=", f"Cookie: not_golden_key={secret}", f"golden_key={secret}; golden_key={secret}"):
        response = await web.post("/api/account/connect", json={"golden_key": header})
        assert response.status_code == 422 and secret not in response.text
    market["get_seller_lots"].assert_not_awaited()
    assert not (await web.get("/api/account")).json()["is_active"]


async def test_partial_import_can_recover_without_reconnecting(panel, market):
    web, _ = panel
    market["get_sales_orders"].side_effect = FunPayParseError("layout changed")
    _, partial = await login(web)
    assert partial["errors"] == ["orders"] and partial["synced"] == partial["chats"] == 1
    market["get_sales_orders"].side_effect = None
    sync = (await web.post("/api/account/sync-lots")).json()
    assert sync["errors"] == [] and sync["orders"] == 1 and sync["created"] == 0
    hits = (await web.get("/api/search", params={"q": "buyer"})).json()
    assert hits["orders"][0]["fp_order_id"] == "OLD" and hits["chats"][0]["id"] == 1
    summary = (await web.get("/api/analytics/summary?period=7d")).json()
    assert summary["forecast_30d"] == 0 and summary["orders_missing_cost"] == 1
    day, = summary["daily"]
    assert day["net_profit"] == 0 and day["revenue"] == 14000 and day["orders_count"] == 1


@pytest.mark.parametrize("prices,rank,step,expected", [
    ([12, 125, 100, 110], 1, 100, 9900),     # dump below 70% of the market median
    ([12, 125, 100, 110], 2, 100, 10900),
    ([12, 125, 100, 110], 3, 100, 12400),
    ([70, 100, 125], 1, 100, 6900),          # boundary itself is still eligible
    ([100, 100.25], 2, 100, 10001),          # large step must not jump to rank one
    ([100, 100], 2, 100, None),              # tied competitors leave no price gap
    ([12, 100, 110], 3, 100, None),          # too few after filtering
])
async def test_price_rank_and_anti_dumping(panel, market, monkeypatch, prices, rank, step, expected):
    web, _ = panel
    await login(web)
    saved = await web.patch("/api/lots/1", json={
        "enabled": True, "min_price": 500, "max_price": 18000, "step_rub": step,
        "target_position": rank, "ignore_dumpers_percent": 30, "include_keywords": ["EU"],
    })
    assert saved.status_code == 200
    competitors = [FunPayLot(str(i), f"seller{i}", str(i), "Game EU", price, True)
                   for i, price in enumerate(prices, 200)]
    competitors.extend([FunPayLot("99", "Seller", "101", "Game EU", 90, True),
                        FunPayLot("98", "other", "98", "Game US", 86, True)])
    monkeypatch.setattr(FunPayClient, "get_subcategory_lots", AsyncMock(return_value=competitors))
    monkeypatch.setattr(FunPayClient, "offer_price", AsyncMock(return_value=150))
    await web.patch("/api/lots/1", json={"marketplace_fee_percent": 0})
    change = AsyncMock()
    monkeypatch.setattr(FunPayClient, "update_lot_price", change)
    decision, = await app.state.scheduler.repricer.run_account_cycle(1, dry_run=True)
    assert decision.new_price == expected
    assert decision.action == ("skip" if expected is None else "dry_run")
    change.assert_not_awaited()


async def test_bump_shared_timer_blocks_manual_and_scheduler(panel, market, monkeypatch):
    web, _ = panel
    market["get_seller_lots"].return_value.append(SellerLot("16", "99", "Game US", 130, "42"))
    await login(web)
    await web.patch("/api/lots/1", json={"auto_bump_enabled": True})
    request = AsyncMock(return_value=httpx.Response(200, json={
        "error": True, "msg": "Подождите 1 час 12 минут 5 секунд.",
    }))
    monkeypatch.setattr(FunPayClient, "_request", request)
    now = datetime.now(timezone.utc)
    result = (await web.post("/api/lots/bump-now")).json()
    assert result["cooldown"] == 1 and result["raised"] == 0
    first, second = (await web.get("/api/lots")).json()
    assert first["next_bump_at"] == second["next_bump_at"]
    deadline = datetime.fromisoformat(first["next_bump_at"]).replace(tzinfo=timezone.utc)
    assert now <= deadline - timedelta(seconds=4325) <= datetime.now(timezone.utc)
    assert (await web.post("/api/lots/bump-now", json={"lot_id": 2})).json()["skipped"] == 1
    await app.state.scheduler.run_bump_cycle()
    request.assert_awaited_once()
    assert request.await_args.args == ("POST", "/lots/raise")
    data = request.await_args.kwargs["data"]
    assert data["game_id"] == "42" and data["node_id"] == "99"


async def test_bump_scheduler_discovers_game_and_ignores_disabled_categories(panel, market, monkeypatch):
    web, _ = panel
    market["get_seller_lots"].return_value = [
        SellerLot("15", "99", "Game EU", 150), SellerLot("16", "87", "Game US", 150),
    ]
    await login(web)
    await web.patch("/api/lots/1", json={"auto_bump_enabled": True})
    request = AsyncMock(side_effect=[
        httpx.Response(200, text='<div data-node-id="87" data-game-id="12"></div>'
                                '<div data-node-id="99" data-game-id="42"></div>'),
        httpx.Response(200, json={"success": True}),
    ])
    monkeypatch.setattr(FunPayClient, "_request", request)
    await app.state.scheduler.run_bump_cycle()
    first, second = (await web.get("/api/lots")).json()
    assert first["category_id"] == "42" and first["next_bump_at"] and not second["next_bump_at"]
    assert request.await_count == 2 and request.await_args.kwargs["data"]["game_id"] == "42"


@pytest.mark.parametrize("reply,expected,escalated", [
    ("Есть в наличии", "Есть в наличии", False),
    (AiUnavailable, "Шаблон", False),
    ("Верну деньги и дам скидку", HANDOFF, True),
])
async def test_scheduler_responds_once_and_obeys_guardrails(
    panel, market, monkeypatch, reply, expected, escalated,
):
    web, _ = panel
    await login(web)
    config = await web.post("/api/ai/settings", json={
        "enabled": True, "auto_send": True, "debounce_sec": 0, "reply_delay_sec": 0,
    })
    assert config.status_code == 200
    assert (await web.post("/api/ai/knowledge", json={
        "title": "Game EU", "content": "Товар есть в наличии", "keywords": "товар"
    })).is_success
    rule = await web.post("/api/autoreplies", json={
        "trigger_keywords": ["привет"], "response_text": "Шаблон",
    })
    assert rule.status_code == 201
    if reply == "Есть в наличии":
        import json
        reply = json.dumps(dict(reply=reply, intent="pre_sale", confidence=1, needs_human=False,
                                summary_for_seller="Наличие"))
    llm = AsyncMock(side_effect=reply) if reply is AiUnavailable else AsyncMock(return_value=reply)
    monkeypatch.setattr(AiResponder, "complete", llm)
    await app.state.scheduler.run_chat_cycle()
    llm.assert_not_awaited()  # initial history must not prompt the bot
    market["get_chat_history"].return_value.messages.append(incoming("2", "Привет, есть товар?"))
    for _ in range(2):
        await app.state.scheduler.run_chat_cycle()
    llm.assert_awaited_once()
    if escalated:
        market["send_chat_message"].assert_not_awaited()
    else:
        market["send_chat_message"].assert_awaited_once_with("22", expected, node="33")
    assert (await web.get("/api/chats")).json()[0]["needs_human"] is escalated


async def test_scheduler_delivers_only_on_verified_payment_and_redacts_echo(panel, market):
    web, factory = panel
    await login(web)
    saved = await web.patch("/api/lots/1", json={
        "auto_delivery_enabled": True, "delivery_template": "{buyer} #{order_id} {item}",
    })
    assert saved.status_code == 200
    product = secrets.token_hex()
    added = await web.post("/api/lots/1/stock/bulk", json={"items": [product, secrets.token_hex()]})
    assert added.json()["added"] == 2
    orders = market["get_sales_orders"].return_value
    pending = replace(orders[0], order_id="NEW", status="pending", lot_id="15")
    orders.extend([replace(orders[0], order_id="BULK", quantity=2, status="pending"),
                   replace(orders[0], order_id="UNCLEAR", title="Game EU Deluxe"), pending])
    await app.state.scheduler.run_analytics_cycle()
    market["send_chat_message"].assert_not_awaited()
    orders[-1] = replace(pending, status="paid")
    for _ in range(2):
        await app.state.scheduler.run_analytics_cycle()
    sent = f"Buyer #NEW {product}"
    market["send_chat_message"].assert_awaited_once_with("22", sent, node="33")
    async with factory() as db:
        item = await db.scalar(select(StockItem).where(StockItem.is_sold.is_(True)))
        assert product not in item.content and decrypt_secret(item.content) == product
        assert (await db.get(Order, item.order_id)).fp_order_id == "NEW"
    market["get_chat_history"].return_value.messages.append(
        FunPayChatMessage("2", "22", "101", "Seller", sent, "outgoing", False, False)
    )
    await app.state.scheduler.run_chat_cycle()
    for path in ("chats", "chats/1/messages", "logs", "lots/1/stock"):
        response = await web.get("/api/" + path)
        assert response.status_code == 200 and product not in response.text
    assert (await web.get("/api/lots")).json()[0]["stock_count"] == 1

@pytest.mark.parametrize("original_buyer,quantity,should_deliver", [
    ("", 1, True), ("Buyer", 1, True), ("Other", 1, False), ("Buyer", 2, False)
])
async def test_payment_fills_missing_link_but_rejects_conflict(
    panel, market, original_buyer, quantity, should_deliver,
):
    web, factory = panel
    await login(web)
    saved = await web.patch("/api/lots/1", json={"auto_delivery_enabled": True, "cost_price": 4000})
    assert saved.status_code == 200
    await web.post("/api/lots/1/stock/bulk", json={"items": [secrets.token_urlsafe()]})
    rows = market["get_sales_orders"].return_value
    rows.append(FunPayOrder("LATE", "Unknown", original_buyer, 0, "pending", quantity=quantity))
    await app.state.scheduler.run_analytics_cycle()
    rows[-1] = replace(rows[-1], buyer_username="Buyer", status="paid", lot_id="15",
                       seller_payout=140, title="Game EU", quantity=1)
    for _ in range(2):
        await app.state.scheduler.run_analytics_cycle()
    assert market["send_chat_message"].await_count == int(should_deliver)
    async with factory() as db:
        item = await db.scalar(select(StockItem))
        assert item.is_sold is should_deliver
        if should_deliver:
            order = await db.get(Order, item.order_id)
            assert order.fp_order_id == "LATE" and order.net_profit == 10000


async def test_empty_catalog_disables_stale_automation_without_deleting_stock(panel, market):
    web, _ = panel
    await login(web)
    await web.patch("/api/lots/1", json={"auto_bump_enabled": True})
    await web.post("/api/lots/1/stock/bulk", json={"items": [secrets.token_urlsafe()]})
    previous = market["get_seller_lots"].return_value
    market["get_seller_lots"].return_value = []
    assert (await web.post("/api/account/sync-lots")).json()["synced"] == 0
    lot, = (await web.get("/api/lots")).json()
    assert not lot["is_active"] and lot["stock_count"] == 1
    assert (await web.post("/api/lots/bump-now")).json()["raised"] == 0
    market["get_seller_lots"].return_value = previous
    assert (await web.post("/api/account/sync-lots")).json()["updated"] == 1
    restored, = (await web.get("/api/lots")).json()
    assert restored["id"] == lot["id"] and restored["is_active"] and restored["stock_count"] == 1


async def test_legacy_sqlite_upgrade_preserves_rows_and_safe_defaults():
    from app.core.database import create_engine, init_db

    engine = create_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as db:
            await db.exec_driver_sql("CREATE TABLE lots (id INTEGER PRIMARY KEY, title TEXT)")
            await db.exec_driver_sql("INSERT INTO lots VALUES (1, 'Existing')")
            await db.exec_driver_sql("CREATE TABLE price_rules (id INTEGER PRIMARY KEY, dry_run BOOLEAN)")
            await db.exec_driver_sql("INSERT INTO price_rules VALUES (1, 1)")
        await init_db(engine)
        await init_db(engine)
        async with engine.connect() as db:
            lot = (await db.exec_driver_sql(
                "SELECT title, auto_delivery_enabled, auto_bump_enabled, delivery_template FROM lots"
            )).one()
            assert lot[:3] == ("Existing", 0, 0) and "{item}" in lot[3]
            rule = (await db.exec_driver_sql(
                "SELECT dry_run, target_position, ignore_dumpers_percent FROM price_rules"
            )).one()
            assert tuple(rule) == (1, 1, 30)
    finally:
        await engine.dispose()

@pytest.mark.parametrize("error,code,active", [
    (FunPayBlockedError, 401, False),
    (FunPayAuthError, 401, False),
    (FunPayRateLimitError, 429, True),
])
@pytest.mark.parametrize("initial", [True, False])
async def test_sync_stops_after_session_error(panel, market, error, code, active, initial):
    web, _ = panel
    marker = secrets.token_urlsafe()
    if not initial:
        await login(web)
        market["get_chat_threads"].reset_mock()
    market["get_sales_orders"].side_effect = error(marker)
    if initial:
        response = await web.post("/api/account/connect", json={"golden_key": secrets.token_hex()})
    else:
        response = await web.post("/api/account/sync-lots")
    assert response.status_code == code
    market["get_chat_threads"].assert_not_awaited()
    assert (await web.get("/api/account")).json()["is_active"] is active
    logs = await web.get("/api/logs")
    assert marker not in logs.text + response.text
    if not active:
        assert (await web.post("/api/lots/bump-now")).status_code == 409
        assert any(row["event_type"] == "funpay_auth_error" for row in logs.json()["items"])


async def test_failed_or_stale_session_does_not_disable_reconnected_account(panel, market, monkeypatch):
    web, factory = panel
    await login(web)
    async with factory() as db:
        previous = await db.get(FpAccount, 1)
    await login(web)
    await app.state.scheduler.record_account_error("chat", previous, FunPayAuthError())
    assert (await web.get("/api/account")).json()["is_active"]
    monkeypatch.setattr(FunPayClient, "verify_and_get_profile", AsyncMock(side_effect=FunPayAuthError))
    response = await web.post("/api/account/connect", json={"golden_key": secrets.token_hex()})
    assert response.status_code == 401
    assert (await web.get("/api/account")).json()["is_active"]


async def test_manual_radar_failure_pauses_only_expired_account(panel, market, monkeypatch):
    web, _ = panel
    await login(web)
    monkeypatch.setattr(FunPayClient, "get_subcategory_lots", AsyncMock(side_effect=FunPayAuthError))
    assert (await web.get("/api/lots/1/radar")).status_code == 401
    assert not (await web.get("/api/account")).json()["is_active"]
    assert (await web.post("/api/repricer/run-now")).status_code == 409

@pytest.mark.parametrize("text,expected", [
    ("сегодня, 00:15", "2026-12-31T21:15:00+00:00"),
    ("вчера, 23:59", "2026-12-31T20:59:00+00:00"),
    ("31 декабря, 22:30", "2026-12-31T19:30:00+00:00"),
    ("29 фев. 2024, 08:40", "2024-02-29T05:40:00+00:00"),
    ("2026-12-17T12:15:00+01:00", "2026-12-17T11:15:00+00:00"),
    ("31 февраля, 04:04", None), ("сегодня, 24:61", None),
    ("завтра, 12:00", None), ("2038-01-01T04:05:06Z", None), (None, None),
])
async def test_order_dates_preserve_local_calendar_and_ignore_invalid_input(text, expected, monkeypatch):
    from app.analytics.dates import order_time
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "funpay_utc_offset_minutes", 180)
    seen = datetime(2026, 12, 31, 22, 30, tzinfo=timezone.utc)
    assert order_time(text, seen) == (datetime.fromisoformat(expected) if expected else seen)


async def test_historical_import_does_not_inflate_forecast_or_backdate_reminders(panel, market, monkeypatch):
    from app.core.config import get_settings
    from app.funpay.parsers import parse_orders

    web, factory = panel
    now = datetime(2026, 12, 17, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(get_settings(), "funpay_utc_offset_minutes", 180)
    monkeypatch.setattr(app.state.scheduler.analytics, "_clock", lambda: now)
    data = """
    <a class="tc-item info" data-id="TODAY">
      <div class="order-desc">Game EU</div><div class="tc-price">100 ₽</div>
      <span class="p-username">Buyer</span><div class="tc-date-time">
      <time datetime="2026-12-16T22:30:00Z">Вчера</time></div>
    </a>"""
    today, = parse_orders(data)
    market["get_sales_orders"].return_value = [
        today, replace(today, order_id="WEEK", date_text="11 декабря, 09:00"),
        replace(today, order_id="PAST", date_text="10 декабря, 23:59"),
    ]
    await login(web)
    result = (await web.get("/api/analytics/summary?period=7d")).json()
    assert result["orders_count"] == 2 and result["forecast_30d"] == 0 and result["orders_missing_cost"] == 2
    assert [row["date"] for row in result["daily"]] == ["2026-12-11", "2026-12-17"]
    assert (await web.get("/api/analytics/summary?period=today")).json()["orders_count"] == 1
    async with factory() as db:
        past = await db.scalar(select(Order).where(Order.fp_order_id == "PAST"))
        assert past.paid_at.replace(tzinfo=timezone.utc) == now
        assert past.created_at.date().isoformat() == "2026-12-10"

async def test_automatic_delivery_echo_cannot_hide_a_buyer_dispute(panel, market, monkeypatch):
    web, _ = panel
    await login(web)
    await web.patch("/api/lots/1", json={"auto_delivery_enabled": True, "delivery_template": "{item}"})
    await web.post("/api/ai/settings", json={"enabled": True, "auto_send": True, "debounce_sec": 0, "reply_delay_sec": 0})
    product = secrets.token_urlsafe()
    await web.post("/api/lots/1/stock/bulk", json={"items": [product]})
    market["get_sales_orders"].return_value.append(FunPayOrder("ISSUE", "Game EU", "Buyer", 140, "paid"))
    await app.state.scheduler.run_analytics_cycle()
    first = await web.get("/api/chats/1/messages")
    assert product not in first.text and first.json()[-1]["text"] == "[товар выдан]"
    market["get_chat_history"].return_value.messages.extend([
        incoming("2", "Нужен арбитраж"),
        FunPayChatMessage("3", "22", "101", "Seller", product, "outgoing", False, False),
    ])
    llm = AsyncMock(side_effect=AssertionError("Disputes cannot go to the model"))
    monkeypatch.setattr(AiResponder, "complete", llm)
    for _ in range(2):
        await app.state.scheduler.run_chat_cycle()
    llm.assert_not_awaited()
    assert market["send_chat_message"].await_count == 1
    assert (await web.get("/api/chats")).json()[0]["needs_human"]
    result = await web.get("/api/chats/1/messages")
    assert product not in result.text
    assert sum(m["text"] == "[товар выдан]" and m["auto"] for m in result.json()) == 1


async def test_delivery_waits_for_unambiguous_payment_evidence(panel, market):
    from app.funpay.parsers import parse_orders

    web, _ = panel
    await login(web)
    await web.patch("/api/lots/1", json={"auto_delivery_enabled": True})
    await web.post("/api/lots/1/stock/bulk", json={"items": [secrets.token_urlsafe()]})
    template = """<a class="tc-item info {extra}" data-id="{order}" data-status="{status}"
                      data-buyer-paid="150" data-offer-id="15">
                  <div class="order-desc">Game EU</div><div class="tc-price">{amount} ₽</div>
                  <span class="p-username">Buyer</span></a>"""
    rows = parse_orders("".join(
        template.format(order=i, status=status, amount=amount, extra=extra)
        for i, (status, amount, extra) in enumerate([
            ("paid", 150, "warning"), ("dispute", 140, ""), ("cancelled", 120, ""),
            ("paid", 0, ""), ("paid", 160, ""),
        ], 1)
    ))
    assert [row.status for row in rows[:3]] == ["refunded", "dispute", "cancelled"]
    market["get_sales_orders"].return_value = rows
    await app.state.scheduler.run_analytics_cycle()
    market["send_chat_message"].assert_not_awaited()
    assert (await web.get("/api/lots/1/stock")).json()["available"] == 1
