import asyncio
import csv
from datetime import timedelta
from io import StringIO
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from app.core import database
from app.core.config import get_settings
from app.core.models import (
    ActivityLog, ChatThread, FpAccount, Lot, Order, StockItem, User, utcnow,
)
from app.core.security import decrypt_secret
from app.funpay.delivery import DeliveryService, stock_secrets, validate_template
from app.web.router import install_web
from app.web.stock import router


@pytest_asyncio.fixture
async def shop(tmp_path, monkeypatch, panel_auth):
    engine = database.create_engine("sqlite+aiosqlite:///" + (tmp_path / "shop.db").as_posix())
    await database.init_db(engine)
    factory = database.create_session_factory(engine)
    monkeypatch.setattr(database, "_session_factory", factory)
    monkeypatch.setattr(get_settings(), "app_secret_key", secrets.token_urlsafe())
    app = FastAPI()
    install_web(app)
    app.include_router(router)
    async with factory() as db:
        db.add(User(username="local", password_hash="!"))
        db.add(FpAccount(user_id=1, fp_user_id="12", user_agent="test", golden_key_enc="unused",
                         nudge_hours=24))
        db.add(Lot(account_id=1, fp_lot_id="21", title="=1+1", current_price=9900,
                   subcategory_id="42", delivery_template="{buyer}: {item} #{order_id}",
                   auto_delivery_enabled=True))
        db.add(ChatThread(account_id=1, chat_id="3", node="4", buyer_username="Buyer"))
        for i in range(2):
            db.add(Order(account_id=1, lot_id=1, fp_order_id=f"A{i}", status="paid",
                         delivery_pending=True, buyer_username="Buyer", paid_at=utcnow(),
                         seller_payout=8000, buyer_paid=9000, cost_snapshot=5000))
        await db.commit()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), auth=panel_auth,
                                     base_url="http://test") as web:
            yield web, factory
    finally:
        await engine.dispose()


@pytest.mark.parametrize("bad", ["no item", "{item} {item}", "{item.upper}", "{item!r}", "{item[0]}"])
def test_validate_template(bad):
    with pytest.raises(ValueError):
        validate_template(bad)


@pytest.mark.asyncio
async def test_atomic_delivery_and_confidential_inventory(shop):
    web, factory = shop
    first, second = secrets.token_hex(), secrets.token_hex()
    url = "/api/lots/1/stock"
    added = await web.post(url + "/bulk", json={"items": f"{first}\n{second}\n{first}"})
    assert added.json() == {"added": 2, "duplicates": 1, "available": 2}
    fake = AsyncMock()

    async def process():
        await DeliveryService(factory).process_orders(1, client=fake, order_ids=[1])

    await asyncio.gather(process(), process())
    await process()
    fake.send_chat_message.assert_awaited_once_with("3", f"Buyer: {first} #A0", node="4")
    async with factory() as db:
        sold = await db.get(StockItem, 1)
        assert sold.order_id == 1 and sold.sold_at and sold.is_sold
        assert first not in sold.content and decrypt_secret(sold.content) == first
        assert await stock_secrets(db, 1) == [first]
        logs = list(await db.scalars(select(ActivityLog)))
        assert any(e.event_type == "stock_low" and e.level == "WARNING" for e in logs)
        assert all(first not in e.message and first not in str(e.details) for e in logs)
    result = await web.get(url)
    assert first not in result.text and second not in result.text
    assert result.json()["sold"] == result.json()["available"] == 1
    assert (await web.delete("/api/stock/1")).status_code == 404
    assert (await web.delete("/api/stock/2")).status_code == 204
    assert (await web.post(url + "/bulk", json={"items":[first]})).json()["added"] == 0


@pytest.mark.asyncio
async def test_reservation_survives_uncertain_send(shop):
    web, factory = shop
    await web.post("/api/lots/1/stock/bulk", json={"items": [secrets.token_hex()]})
    fake = AsyncMock()
    fake.send_chat_message.side_effect = TimeoutError
    service = DeliveryService(factory)
    await service.process_orders(1, client=fake, order_ids=[1, 2])
    await service.process_orders(1, client=fake, order_ids=[1, 2])
    assert fake.send_chat_message.await_count == 1
    report = (await web.get("/api/lots/1/stock")).json()
    assert report["reserved"] == 1 and report["available"] == report["sold"] == 0
    assert (await web.delete("/api/stock/1")).status_code == 404
    async with factory() as db:
        assert (await db.get(Order, 2)).delivery_pending


@pytest.mark.asyncio
async def test_delivery_waits_for_unique_chat_and_deduplicates_warning(shop):
    web, factory = shop
    await web.post("/api/lots/1/stock/bulk", json={"items": [secrets.token_hex()]})
    async with factory() as db:
        db.add(ChatThread(account_id=1, chat_id="5", node="6", buyer_username="Buyer"))
        await db.commit()
    fake = AsyncMock()
    service = DeliveryService(factory)
    for _ in range(2):
        await service.process_orders(1, client=fake, order_ids=[1])
    fake.send_chat_message.assert_not_awaited()
    async with factory() as db:
        assert (await db.get(Order, 1)).delivery_pending
        assert (await db.get(StockItem, 1)).order_id is None
        assert (await db.scalars(select(ActivityLog).where(
            ActivityLog.event_type == "delivery_wait_chat"
        ))).one()


@pytest.mark.asyncio
async def test_nudge_once_after_payment_and_never_for_human_or_unconfirmed_sync(shop):
    _, factory = shop
    fake = AsyncMock()
    service = DeliveryService(factory)
    async with factory() as db:
        (await db.get(Lot, 1)).auto_delivery_enabled = False
        order = await db.get(Order, 1)
        order.delivery_pending = False
        order.paid_at = utcnow() - timedelta(hours=23)
        await db.commit()
    await service.process_orders(1, client=fake, order_ids=[1])
    async with factory() as db:
        (await db.get(Order, 1)).paid_at = utcnow() - timedelta(hours=25)
        (await db.get(ChatThread, 1)).needs_human = True
        await db.commit()
    await service.process_orders(1, client=fake, order_ids=[1])
    async with factory() as db:
        (await db.get(ChatThread, 1)).needs_human = False
        await db.commit()
    await service.process_orders(1, client=fake, order_ids=[])
    assert not fake.send_chat_message.called
    await asyncio.gather(*(service.process_orders(1, client=fake, order_ids=[1]) for _ in range(2)))
    fake.send_chat_message.assert_not_awaited()
    async with factory() as db:
        db.add(StockItem(lot_id=1, order_id=1, is_sold=True, content="masked"))
        await db.commit()
    await asyncio.gather(*(service.process_orders(1, client=fake, order_ids=[1]) for _ in range(2)))
    assert fake.send_chat_message.await_count == 1
    assert "A0" in fake.send_chat_message.await_args.args[1]


@pytest.mark.asyncio
async def test_csv_financials_and_formula_escape(shop):
    web, factory = shop
    async with factory() as db:
        (await db.get(Order, 2)).buyer_paid = None
        await db.commit()
    response = await web.get("/api/orders/export.csv")
    assert response.status_code == 200
    rows = list(csv.reader(StringIO(response.content.decode("utf-8-sig")), delimiter=";"))
    assert len(rows) == 3
    assert rows[1][1:7] == ["A0", "'=1+1", "80,00", "50,00", "10,00", "30,00"]
    assert rows[2][5] == ""
