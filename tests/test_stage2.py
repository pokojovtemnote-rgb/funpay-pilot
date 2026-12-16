from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.analytics.service import AnalyticsService
from app.core.database import create_engine, create_session_factory, init_db
from app.core.models import (
    ActivityLog,
    AutoReplyCooldown,
    AutoReplyRule,
    ChatMessage,
    ChatThread,
    FpAccount,
    Lot,
    Order,
    PriceRule,
    User,
)
from app.funpay.chat import AutoReplyService, ChatService
from app.funpay.client import FunPayClient
from app.funpay.parsers import FunPayChatHistory, FunPayLot, FunPayOrder, parse_chat_history, parse_chat_threads
from app.funpay.repricer import RepricerService
from app.main import app


class FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class FakeFunPayClient:
    def __init__(
        self,
        *,
        lots_by_sub=None,
        orders=None,
        chat_threads=None,
        histories=None,
    ) -> None:
        self.lots_by_sub = lots_by_sub or {}
        self.orders = list(orders or [])
        self.chat_threads = list(chat_threads or [])
        self.histories = dict(histories or {})
        self.lots_calls: list[int] = []
        self.update_calls: list[tuple[int, float]] = []
        self.order_calls = 0
        self.sent: list[tuple[str, str, str | None]] = []
        self.closed = False

    async def get_subcategory_lots(self, subcategory_id: int) -> list[FunPayLot]:
        self.lots_calls.append(subcategory_id)
        return list(self.lots_by_sub.get(subcategory_id, []))

    async def update_lot_price(self, lot_id: int, new_price: float) -> None:
        self.update_calls.append((lot_id, new_price))

    async def get_sales_orders(self, limit: int = 50) -> list[FunPayOrder]:
        self.order_calls += 1
        return list(self.orders[:limit])

    async def get_chat_threads(self):
        return list(self.chat_threads)

    async def get_chat_history(self, chat_id: str) -> FunPayChatHistory:
        return self.histories[str(chat_id)]

    async def send_chat_message(self, chat_id: str, text: str, *, node: str | None = None):
        self.sent.append((str(chat_id), text, node))
        return {"status": "OK"}

    async def aclose(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{(tmp_path / 'stage2.db').as_posix()}")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as session:
        user = User(username="seller", password_hash="hash-value")
        session.add(user)
        await session.flush()
        account = FpAccount(
            user_id=user.id,
            golden_key_enc="v1:encrypted-test-value",
            user_agent="Mozilla/5.0 TestAgent",
            fp_user_id="100",
            fp_username="MySeller",
        )
        session.add(account)
        await session.commit()
        account_id = account.id
    try:
        yield {"engine": engine, "factory": factory, "account_id": account_id}
    finally:
        await engine.dispose()


async def add_lot_with_rule(
    factory,
    account_id: int,
    *,
    fp_lot_id: str,
    subcategory_id: str = "146",
    title: str = "Steam аккаунт 30 дней EU",
    current_price: int,
    cost_price: int | None = None,
    **rule_kwargs,
) -> tuple[int, int]:
    async with factory() as session:
        lot = Lot(
            account_id=account_id,
            fp_lot_id=fp_lot_id,
            subcategory_id=subcategory_id,
            title=title,
            current_price=current_price,
            cost_price=cost_price,
        )
        session.add(lot)
        await session.flush()
        rule_kwargs.setdefault("enabled", True)
        rule = PriceRule(lot_id=lot.id, **rule_kwargs)
        session.add(rule)
        await session.commit()
        return lot.id, rule.id


# ---------------------------------------------------------------------------
# Repricer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repricer_filters_keywords_own_lots_and_groups_subcategory_requests(db):
    lot1, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="5001",
        subcategory_id="146",
        current_price=10000,
        cost_price=5000,
        min_price=8000,
        max_price=12000,
        step_rub=100,
        include_keywords=["steam", "30", "eu"],
        exclude_keywords=["пробный"],
        competitor_whitelist=[],
        only_online=False,
        floor_strategy="hold_min",
        min_change_interval_sec=0,
    )
    lot2, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="5002",
        subcategory_id="146",
        title="Steam аккаунт 30 дней EU",
        current_price=9900,
        cost_price=0,
        min_price=8000,
        max_price=12000,
        step_rub=100,
        include_keywords=["steam", "30", "eu"],
        exclude_keywords=["пробный"],
        floor_strategy="hold_min",
        min_change_interval_sec=0,
    )
    competitors = [
        FunPayLot("4999", "MySeller", "100", "Steam аккаунт 30 дней EU", 50.0, True),
        FunPayLot("6001", "CheapSeller", "200", "Steam аккаунт 30 дней EU пробный", 10.0, True),
        FunPayLot("6002", "WeekSeller", "201", "Steam аккаунт 7 дней EU", 20.0, True),
        FunPayLot("6003", "FastSeller", "300", "STEAM Аккаунт 30 Дней eu", 95.0, True),
        FunPayLot("6004", "OtherSeller", "301", "Steam аккаунт 30 дней EU", 120.0, True),
    ]
    client = FakeFunPayClient(lots_by_sub={146: competitors})
    clock = FakeClock()
    service = RepricerService(db["factory"], client=client, clock=clock)

    decisions = await service.run_account_cycle(db["account_id"])

    assert client.lots_calls == [146]
    assert sorted(client.update_calls) == [(5001, 94.0), (5002, 94.0)]
    assert len(decisions) == 2
    async with db["factory"]() as session:
        stored1 = await session.get(Lot, lot1)
        stored2 = await session.get(Lot, lot2)
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert stored1.current_price == 9400
    assert stored2.current_price == 9400
    change_logs = [log for log in logs if log.event_type == "repricer_price_changed"]
    assert len(change_logs) == 2
    assert all(log.details["new_price"] == 9400 for log in change_logs)


@pytest.mark.asyncio
async def test_repricer_clamps_corridor_and_protects_floor_and_cost(db):
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    lot_max, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7001",
        subcategory_id="201",
        title="Item max",
        current_price=10000,
        min_price=8000,
        max_price=15000,
        step_rub=100,
        floor_strategy="hold_min",
    )
    lot_hold, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7002",
        subcategory_id="202",
        title="Item hold",
        current_price=12000,
        cost_price=8000,
        min_price=9000,
        max_price=13000,
        step_rub=100,
        floor_strategy="hold_min",
    )
    lot_reset, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7003",
        subcategory_id="203",
        title="Item reset",
        current_price=12000,
        cost_price=8000,
        min_price=9000,
        max_price=13000,
        step_rub=100,
        floor_strategy="reset_max",
    )
    lot_cost, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7004",
        subcategory_id="204",
        title="Item cost",
        current_price=12000,
        cost_price=9000,
        min_price=8000,
        max_price=13000,
        step_rub=100,
        floor_strategy="hold_min",
    )
    lot_same, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7005",
        subcategory_id="205",
        title="Item same",
        current_price=9900,
        min_price=5000,
        max_price=15000,
        step_rub=100,
        floor_strategy="hold_min",
    )
    lot_cooldown, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="7006",
        subcategory_id="206",
        title="Item cooldown",
        current_price=10000,
        min_price=5000,
        max_price=15000,
        step_rub=100,
        floor_strategy="hold_min",
        min_change_interval_sec=60,
    )
    async with db["factory"]() as session:
        rule_cooldown = (
            await session.execute(select(PriceRule).where(PriceRule.lot_id == lot_cooldown))
        ).scalar_one()
        rule_cooldown.last_repriced_at = now - timedelta(seconds=10)
        await session.commit()

    client = FakeFunPayClient(
        lots_by_sub={
            201: [FunPayLot("9001", "Comp", "900", "Item max", 200.0, True)],
            202: [FunPayLot("9002", "Comp", "900", "Item hold", 70.0, True)],
            203: [FunPayLot("9003", "Comp", "900", "Item reset", 70.0, True)],
            204: [FunPayLot("9004", "Comp", "900", "Item cost", 85.0, True)],
            205: [FunPayLot("9005", "Comp", "900", "Item same", 100.0, True)],
            206: [FunPayLot("9006", "Comp", "900", "Item cooldown", 95.0, True)],
        }
    )
    service = RepricerService(db["factory"], client=client, clock=lambda: now)

    decisions = await service.run_account_cycle(db["account_id"])

    updates = dict(client.update_calls)
    assert updates == {7001: 150.0, 7002: 90.0, 7003: 130.0, 7004: 90.0}
    assert 7005 not in updates
    assert 7006 not in updates
    by_lot = {d.fp_lot_id: d for d in decisions}
    assert by_lot["7005"].reason == "unchanged"
    assert by_lot["7006"].reason == "cooldown"

    async with db["factory"]() as session:
        prices = {
            lot_id: (await session.get(Lot, lot_id)).current_price
            for lot_id in (lot_max, lot_hold, lot_reset, lot_cost, lot_same, lot_cooldown)
        }
    assert prices == {
        lot_max: 15000,
        lot_hold: 9000,
        lot_reset: 13000,
        lot_cost: 9000,
        lot_same: 9900,
        lot_cooldown: 10000,
    }


@pytest.mark.asyncio
async def test_repricer_dry_run_logs_without_calling_update(db):
    lot_id, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="8001",
        subcategory_id="301",
        title="Dry run item",
        current_price=10000,
        min_price=7000,
        max_price=12000,
        step_percent=Decimal("0.5"),
        min_change_interval_sec=0,
    )
    client = FakeFunPayClient(
        lots_by_sub={301: [FunPayLot("9999", "Comp", "999", "Dry run item", 100.0, True)]}
    )
    service = RepricerService(db["factory"], client=client, clock=FakeClock())

    decisions = await service.run_account_cycle(db["account_id"], dry_run=True)

    assert client.update_calls == []
    assert len(decisions) == 1
    assert decisions[0].action == "dry_run"
    assert decisions[0].new_price == 9950
    async with db["factory"]() as session:
        lot = await session.get(Lot, lot_id)
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert lot.current_price == 10000
    dry_logs = [log for log in logs if log.event_type == "repricer_dry_run"]
    assert len(dry_logs) == 1
    assert dry_logs[0].details["new_price"] == 9950
    assert dry_logs[0].details["dry_run"] is True


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analytics_sync_links_lots_calculates_profit_and_is_idempotent(db):
    lot_a, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="5001",
        subcategory_id="146",
        title="Steam аккаунт 30 дней EU",
        current_price=9950,
        cost_price=30000,
        step_rub=100,
    )
    lot_b, _ = await add_lot_with_rule(
        db["factory"],
        db["account_id"],
        fp_lot_id="5002",
        subcategory_id="146",
        title="Steam аккаунт 7 дней EU",
        current_price=5000,
        cost_price=None,
        step_rub=100,
    )
    client = FakeFunPayClient(
        orders=[
            FunPayOrder("ORD001", "Steam аккаунт 30 дней EU", "BuyerOne", 950.0, "paid"),
            FunPayOrder("ORD002", "Steam аккаунт 7 дней EU", "BuyerTwo", 500.0, "closed"),
            FunPayOrder("ORD003", "Steam аккаунт 30 дней EU", "BuyerThree", 300.0, "refunded"),
        ]
    )
    clock = FakeClock()
    service = AnalyticsService(db["factory"], client=client, clock=clock)

    first = await service.sync_orders(db["account_id"])
    assert len(first) == 3
    assert client.order_calls == 1

    async with db["factory"]() as session:
        orders = (await session.execute(select(Order))).scalars().all()
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    stored = {o.fp_order_id: o for o in orders}
    assert set(stored) == {"ORD001", "ORD002", "ORD003"}
    assert stored["ORD001"].lot_id == lot_a
    assert stored["ORD001"].seller_payout == 95000
    assert stored["ORD001"].cost_snapshot == 30000
    assert stored["ORD001"].net_profit == 65000
    assert stored["ORD002"].lot_id == lot_b
    assert stored["ORD002"].cost_snapshot == 0
    assert stored["ORD002"].net_profit == 50000
    assert any(log.event_type == "order_new" and log.is_read is False for log in logs)

    # History of cost is preserved; repeated sync updates status without duplicates.
    async with db["factory"]() as session:
        lot = await session.get(Lot, lot_a)
        lot.cost_price = 40000
        await session.commit()
    client.orders[0] = replace(client.orders[0], status="closed")
    second = await service.sync_orders(db["account_id"])
    assert len(second) == 3

    async with db["factory"]() as session:
        orders = (await session.execute(select(Order))).scalars().all()
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert len(orders) == 3
    order_one = next(o for o in orders if o.fp_order_id == "ORD001")
    assert order_one.status == "closed"
    assert order_one.cost_snapshot == 30000
    assert order_one.net_profit == 65000
    assert sum(1 for log in logs if log.event_type == "order_status_changed") == 1

    summary = await service.get_summary(db["account_id"], period="all")
    assert summary.revenue == 145000
    assert summary.total_cost == 30000
    assert summary.net_profit == 115000
    assert summary.paid_orders_count == 2
    assert summary.average_margin_percent == pytest.approx(115000 / 145000 * 100)
    assert summary.top_lots[0]["title"] == "Steam аккаунт 30 дней EU"
    assert summary.top_lots[0]["net_profit"] == 65000
    assert len(summary.top_lots) == 2


@pytest.mark.asyncio
async def test_analytics_period_aggregation(db):
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    async def insert_order(fp_order_id, created_at, payout, cost, status):
        async with db["factory"]() as session:
            session.add(
                Order(
                    account_id=db["account_id"],
                    fp_order_id=fp_order_id,
                    title=f"Order {fp_order_id}",
                    buyer_username="Buyer",
                    seller_payout=payout,
                    cost_snapshot=cost,
                    net_profit=payout - cost,
                    status=status,
                    created_at=created_at,
                )
            )
            await session.commit()

    await insert_order("TODAY", now, 10000, 4000, "paid")
    await insert_order("TEN", now - timedelta(days=10), 20000, 5000, "paid")
    await insert_order("FORTY", now - timedelta(days=40), 30000, 10000, "closed")
    await insert_order("REFUND", now, 5000, 1000, "refunded")
    service = AnalyticsService(db["factory"], client=FakeFunPayClient(), clock=lambda: now)

    today = await service.get_summary(db["account_id"], period="today")
    week = await service.get_summary(db["account_id"], period="7d")
    month = await service.get_summary(db["account_id"], period="30d")
    all_time = await service.get_summary(db["account_id"], period="all")

    assert (today.revenue, today.total_cost, today.net_profit, today.paid_orders_count) == (
        10000,
        4000,
        6000,
        1,
    )
    assert (week.net_profit, week.paid_orders_count) == (6000, 1)
    assert (month.revenue, month.total_cost, month.net_profit, month.paid_orders_count) == (
        30000,
        9000,
        21000,
        2,
    )
    assert (all_time.revenue, all_time.total_cost, all_time.net_profit, all_time.paid_orders_count) == (
        60000,
        19000,
        41000,
        3,
    )
    all_summaries = await service.get_all_summaries(db["account_id"])
    assert set(all_summaries) == {"today", "7d", "30d", "all"}
    assert all_summaries["30d"].net_profit == 21000


# ---------------------------------------------------------------------------
# Chat parsing and client methods
# ---------------------------------------------------------------------------

CHAT_THREADS_HTML = """
<!doctype html>
<html><body data-app-data='{"csrf-token":"chat-csrf-1","userId":"100","locale":"ru"}'>
  <div class="chat-list">
    <a class="contact-item unread" data-id="555" data-name="users-100-200"
       data-node-msg="9001" data-user-msg="9000" href="/chat/?node=555">
      <div class="media-user-name">BuyerOne</div>
      <div class="contact-item-message">Есть в наличии?</div>
    </a>
  </div>
</body></html>
"""

CHAT_HISTORY_HTML = """
<!doctype html>
<html><body data-app-data='{"csrf-token":"chat-csrf-1","userId":"100","locale":"ru"}'>
  <div class="chat-header">
    <div class="media-user-name"><a href="/users/200/">BuyerOne</a></div>
  </div>
  <div class="chat-messages">
    <div class="chat-msg-item" id="message-9000" data-author="200">
      <div class="chat-message income" data-author="200">
        <div class="media-user-name"><a href="/users/200/">BuyerOne</a></div>
        <div class="chat-msg-text">Есть в наличии?</div>
      </div>
    </div>
    <div class="chat-msg-item" id="message-9001" data-author="100">
      <div class="chat-message outcome" data-author="100">
        <div class="chat-msg-text">Да, в наличии.</div>
      </div>
    </div>
  </div>
</body></html>
"""


class RecordingLimiter:
    def __init__(self) -> None:
        self.limit_calls: list[str] = []

    @asynccontextmanager
    async def limit(self, key: str = "default"):
        self.limit_calls.append(key)
        yield

    async def defer(self, key: str, seconds: float) -> None:
        return None


def test_chat_parsers_parse_threads_history_and_directions():
    threads = parse_chat_threads(CHAT_THREADS_HTML)
    assert len(threads) == 1
    thread = threads[0]
    assert thread.chat_id == "555"
    assert thread.node == "users-100-200"
    assert thread.buyer_username == "BuyerOne"
    assert thread.unread is True
    assert thread.last_message == "Есть в наличии?"

    history = parse_chat_history(CHAT_HISTORY_HTML, "555", own_user_id="100")
    assert history.chat_id == "555"
    assert history.buyer_username == "BuyerOne"
    assert history.buyer_id == "200"
    assert len(history.messages) == 2
    incoming, outgoing = history.messages
    assert incoming.message_id == "9000"
    assert incoming.text == "Есть в наличии?"
    assert incoming.direction == "incoming"
    assert incoming.is_incoming is True
    assert incoming.author_username == "BuyerOne"
    assert incoming.author_id == "200"
    assert outgoing.message_id == "9001"
    assert outgoing.text == "Да, в наличии."
    assert outgoing.direction == "outgoing"
    assert outgoing.is_incoming is False


@pytest.mark.asyncio
async def test_chat_client_methods_parse_and_send_via_limiter():
    limiter = RecordingLimiter()
    captured: list[tuple[str, str, dict[str, list[str]]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode("utf-8")) if request.content else {}
        captured.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/chat/sendMessage":
            return httpx.Response(200, json={"status": "OK"})
        if request.url.path == "/chat/" and request.url.params.get("node") == "555":
            return httpx.Response(200, text=CHAT_HISTORY_HTML)
        if request.url.path == "/chat/":
            return httpx.Response(200, text=CHAT_THREADS_HTML)
        return httpx.Response(404, text="not found")

    client = FunPayClient(
        secrets.token_hex(),
        "Mozilla/5.0 TestAgent",
        rate_limiter=limiter,
        transport=httpx.MockTransport(handler),
    )
    try:
        threads = await client.get_chat_threads()
        assert [t.chat_id for t in threads] == ["555"]
        assert client.csrf_token == "chat-csrf-1"

        history = await client.get_chat_history("555")
        assert [m.text for m in history.messages] == ["Есть в наличии?", "Да, в наличии."]

        await client.send_chat_message("555", "Спасибо за ожидание", node="users-100-200")

        assert len(limiter.limit_calls) == 3
        method, path, body = captured[-1]
        assert method == "POST"
        assert path == "/chat/sendMessage"
        assert body["chat_id"] == ["555"]
        assert body["message"] == ["Спасибо за ожидание"]
        assert body["node"] == ["users-100-200"]
        assert body["csrf_token"] == ["chat-csrf-1"]
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Chat sync, manual replies and auto-reply
# ---------------------------------------------------------------------------


async def seed_thread_and_message(
    factory,
    account_id: int,
    *,
    chat_id: str = "555",
    node: str = "users-100-200",
    buyer: str = "BuyerOne",
    text: str = "Есть в наличии?",
    fp_message_id: str = "m1",
    processed: bool = False,
) -> tuple[int, int]:
    async with factory() as session:
        thread = (
            await session.execute(
                select(ChatThread).where(
                    ChatThread.account_id == account_id,
                    ChatThread.chat_id == chat_id,
                )
            )
        ).scalar_one_or_none()
        if thread is None:
            thread = ChatThread(
                account_id=account_id,
                chat_id=chat_id,
                node=node,
                buyer_username=buyer,
                buyer_id="200",
                unread_count=0,
            )
            session.add(thread)
            await session.flush()
        message = ChatMessage(
            account_id=account_id,
            thread_id=thread.id,
            fp_message_id=fp_message_id,
            author_username=buyer,
            author_id="200",
            text=text,
            direction="incoming",
            is_incoming=True,
            is_system=False,
            is_read=False,
            auto_reply_processed=processed,
        )
        session.add(message)
        thread.unread_count = int(thread.unread_count or 0) + 1
        thread.last_message_text = text
        await session.commit()
        return thread.id, message.id


@pytest.mark.asyncio
async def test_auto_reply_triggers_and_enforces_cooldown(db):
    thread_id, first_message_id = await seed_thread_and_message(db["factory"], db["account_id"])
    async with db["factory"]() as session:
        session.add(
            AutoReplyRule(
                account_id=db["account_id"],
                name="Availability",
                trigger_keywords=["наличие", "купить"],
                response_text="Да, товар в наличии.",
                cooldown_sec=60,
                enabled=True,
                priority=10,
            )
        )
        await session.commit()

    client = FakeFunPayClient()
    clock = FakeClock()
    service = AutoReplyService(db["factory"], client=client, clock=clock)

    first = await service.process_account(db["account_id"])
    assert len(first) == 1
    assert first[0].status == "sent"
    assert first[0].rule_id is not None
    assert client.sent == [("555", "Да, товар в наличии.", "users-100-200")]

    async with db["factory"]() as session:
        incoming = await session.get(ChatMessage, first_message_id)
        outgoing = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.thread_id == thread_id,
                    ChatMessage.direction == "outgoing",
                )
            )
        ).scalars().all()
        cooldowns = (await session.execute(select(AutoReplyCooldown))).scalars().all()
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert incoming.auto_reply_processed is True
    assert len(outgoing) == 1
    assert outgoing[0].text == "Да, товар в наличии."
    assert outgoing[0].is_read is True
    assert len(cooldowns) == 1
    assert cooldowns[0].buyer_username == "BuyerOne"
    assert cooldowns[0].last_replied_at.replace(tzinfo=timezone.utc) == clock.now
    assert any(log.event_type == "auto_reply_sent" and log.is_read is False for log in logs)

    _, second_message_id = await seed_thread_and_message(
        db["factory"],
        db["account_id"],
        fp_message_id="m2",
        text="Когда будет наличие?",
    )
    second = await service.process_account(db["account_id"])
    assert client.sent == [("555", "Да, товар в наличии.", "users-100-200")]
    assert second[0].status == "cooldown"
    async with db["factory"]() as session:
        second_message = await session.get(ChatMessage, second_message_id)
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert second_message.auto_reply_processed is True
    assert any(log.event_type == "auto_reply_cooldown" for log in logs)

    clock.now += timedelta(seconds=61)
    await seed_thread_and_message(
        db["factory"],
        db["account_id"],
        fp_message_id="m3",
        text="Хочу купить",
    )
    third = await service.process_account(db["account_id"])
    assert third[0].status == "sent"
    assert len(client.sent) == 2


@pytest.mark.asyncio
async def test_chat_sync_stores_messages_and_manual_reply_pauses_autoreply(db):
    history = parse_chat_history(CHAT_HISTORY_HTML, "555", own_user_id="100")
    thread_shortcut = parse_chat_threads(CHAT_THREADS_HTML)[0]
    client = FakeFunPayClient(
        chat_threads=[thread_shortcut],
        histories={"555": history},
    )
    clock = FakeClock()
    chat_service = ChatService(db["factory"], client=client, clock=clock)

    result = await chat_service.sync_account(db["account_id"])
    assert result.new_messages_count == 2

    async with db["factory"]() as session:
        thread = (await session.execute(select(ChatThread))).scalar_one()
        messages = (await session.execute(select(ChatMessage).order_by(ChatMessage.id))).scalars().all()
        logs = (await session.execute(select(ActivityLog))).scalars().all()
    assert thread.chat_id == "555"
    assert thread.buyer_username == "BuyerOne"
    assert thread.unread_count == 1
    assert [m.direction for m in messages] == ["incoming", "outgoing"]
    assert messages[0].is_read is False
    assert messages[1].is_read is True
    assert [log.event_type for log in logs].count("chat_message_new") == 1

    async with db["factory"]() as session:
        session.add(
            AutoReplyRule(
                account_id=db["account_id"],
                trigger_keywords=["наличие"],
                response_text="Автоответ",
                cooldown_sec=60,
                enabled=True,
            )
        )
        await session.commit()

    sent_before = len(client.sent)
    await chat_service.send_reply(thread.id, "Ручной ответ оператора")
    assert client.sent[-1] == ("555", "Ручной ответ оператора", "users-100-200")

    async with db["factory"]() as session:
        stored_thread = await session.get(ChatThread, thread.id)
        outgoing = (
            await session.execute(
                select(ChatMessage)
                .where(ChatMessage.thread_id == thread.id, ChatMessage.direction == "outgoing")
                .order_by(ChatMessage.id)
            )
        ).scalars().all()
        messages = (await session.execute(select(ChatMessage))).scalars().all()
        cooldowns = (await session.execute(select(AutoReplyCooldown))).scalars().all()
    assert stored_thread.unread_count == 0
    assert outgoing[-1].text == "Ручной ответ оператора"
    assert all(m.is_read for m in messages if m.direction == "incoming")
    assert len(cooldowns) == 1

    # New buyer message right after manual reply must not receive an immediate auto-reply.
    async with db["factory"]() as session:
        from app.core.models import AutoReplyRule as RuleModel  # local alias for clarity

        rule = (await session.execute(select(RuleModel))).scalar_one()
        session.add(
            ChatMessage(
                account_id=db["account_id"],
                thread_id=thread.id,
                fp_message_id="manual-follow-up",
                author_username="BuyerOne",
                author_id="200",
                text="Есть наличие?",
                direction="incoming",
                is_incoming=True,
                auto_reply_processed=False,
            )
        )
        await session.commit()
    auto_service = AutoReplyService(db["factory"], client=client, clock=clock)
    outcome = await auto_service.process_account(db["account_id"])
    assert outcome[0].status == "cooldown"
    assert len(client.sent) == sent_before + 1


@pytest.mark.asyncio
async def test_chat_first_sync_keeps_history_as_baseline_without_autoreply(db):
    history = parse_chat_history(CHAT_HISTORY_HTML, "555", own_user_id="100")
    thread_shortcut = parse_chat_threads(CHAT_THREADS_HTML)[0]
    async with db["factory"]() as session:
        session.add(
            AutoReplyRule(
                account_id=db["account_id"],
                trigger_keywords=["наличие"],
                response_text="Ответ",
                cooldown_sec=30,
                enabled=True,
            )
        )
        await session.commit()
    client = FakeFunPayClient(chat_threads=[thread_shortcut], histories={"555": history})
    chat_service = ChatService(db["factory"], client=client, clock=FakeClock())
    await chat_service.sync_account(db["account_id"])

    auto_service = AutoReplyService(
        db["factory"], client=client, chat_service=chat_service, clock=FakeClock()
    )
    outcomes = await auto_service.process_account(db["account_id"])
    assert outcomes == []
    assert client.sent == []
    async with db["factory"]() as session:
        incoming = (
            await session.execute(
                select(ChatMessage).where(ChatMessage.direction == "incoming")
            )
        ).scalar_one()
    assert incoming.is_read is False
    assert incoming.auto_reply_processed is True


# ---------------------------------------------------------------------------
# Scheduler HTTP endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_pause_resume_and_status_endpoints(panel_auth):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", auth=panel_auth) as client:
        status = await client.get("/api/scheduler/status")
        assert status.status_code == 200
        assert "paused" in status.json()

        paused = await client.post("/api/scheduler/pause")
        assert paused.status_code == 200
        assert paused.json()["paused"] is True

        status_paused = await client.get("/api/scheduler/status")
        assert status_paused.status_code == 200
        assert status_paused.json()["paused"] is True

        resumed = await client.post("/api/scheduler/resume")
        assert resumed.status_code == 200
        assert resumed.json()["paused"] is False

        status_resumed = await client.get("/api/scheduler/status")
        assert status_resumed.json()["paused"] is False
