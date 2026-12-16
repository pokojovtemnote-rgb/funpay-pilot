from __future__ import annotations

import asyncio
import secrets
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from app.core.database import create_engine, create_session_factory, init_db
from app.core.models import (
    ActivityLog,
    AutoReplyRule,
    FpAccount,
    Lot,
    Order,
    PriceRule,
    User,
)
from app.core.security import (
    SecretCipher,
    SecretDecryptionError,
    decrypt_golden_key,
    decrypt_proxy,
    encrypt_golden_key,
    encrypt_proxy,
)
from app.funpay.rate_limiter import FunPayRateLimiter

TEST_SECRET = secrets.token_urlsafe()
FAKE_GOLDEN_KEY = secrets.token_hex()


class SecurityTest(unittest.TestCase):
    def test_golden_key_roundtrip_and_randomized_ciphertext(self) -> None:
        token_one = encrypt_golden_key(FAKE_GOLDEN_KEY, secret_key=TEST_SECRET)
        token_two = encrypt_golden_key(FAKE_GOLDEN_KEY, secret_key=TEST_SECRET)

        self.assertNotEqual(token_one, token_two)
        self.assertNotIn(FAKE_GOLDEN_KEY, token_one)
        self.assertTrue(token_one.startswith("v1:"))
        self.assertEqual(decrypt_golden_key(token_one, secret_key=TEST_SECRET), FAKE_GOLDEN_KEY)
        self.assertEqual(decrypt_golden_key(token_two, secret_key=TEST_SECRET), FAKE_GOLDEN_KEY)

    def test_proxy_roundtrip_and_wrong_key_rejected(self) -> None:
        proxy = "socks5://proxy.invalid:1080"
        token = encrypt_proxy(proxy, secret_key=TEST_SECRET)

        self.assertNotIn(proxy, token)
        self.assertEqual(decrypt_proxy(token, secret_key=TEST_SECRET), proxy)
        with self.assertRaises(SecretDecryptionError):
            decrypt_proxy(token, secret_key="another-secret")

    def test_tampered_token_rejected(self) -> None:
        token = encrypt_golden_key(FAKE_GOLDEN_KEY, secret_key=TEST_SECRET)
        tampered = token[:-2] + ("AA" if not token.endswith("AA") else "BB")

        with self.assertRaises(SecretDecryptionError):
            decrypt_golden_key(tampered, secret_key=TEST_SECRET)

    def test_empty_secret_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SecretCipher("")

    def test_cipher_repr_does_not_leak_secret(self) -> None:
        cipher = SecretCipher(TEST_SECRET)
        self.assertNotIn(TEST_SECRET, repr(cipher))


class DatabaseModelsTest(unittest.IsolatedAsyncioTestCase):
    async def test_models_roundtrip_in_async_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test.db"
            engine = create_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
            session_factory = create_session_factory(engine)
            try:
                await init_db(engine)

                golden_key_enc = encrypt_golden_key(FAKE_GOLDEN_KEY, secret_key=TEST_SECRET)
                proxy_enc = encrypt_proxy("socks5://proxy.invalid:1080", secret_key=TEST_SECRET)

                async with session_factory() as session:
                    user = User(
                        username="seller",
                        password_hash="hash-value",
                        telegram_user_id="100200300",
                        telegram_chat_id="100200300",
                    )
                    session.add(user)
                    await session.flush()

                    account = FpAccount(
                        user_id=user.id,
                        golden_key_enc=golden_key_enc,
                        user_agent="Mozilla/5.0 TestAgent",
                        proxy_url=proxy_enc,
                        fp_user_id="1234567",
                        fp_username="PilotSeller",
                    )
                    session.add(account)
                    await session.flush()

                    lot = Lot(
                        account_id=account.id,
                        fp_lot_id="61000001",
                        subcategory_id="146",
                        title="Steam аккаунт 30 дней EU",
                        current_price=9950,
                        cost_price=3000,
                    )
                    session.add(lot)
                    await session.flush()

                    rule = PriceRule(
                        lot_id=lot.id,
                        min_price=8500,
                        max_price=12000,
                        step_rub=100,
                        include_keywords=["steam", "eu"],
                        exclude_keywords=["пробный"],
                        competitor_whitelist=["FastSeller"],
                    )
                    order = Order(
                        account_id=account.id,
                        fp_order_id="ABC12345",
                        lot_id=lot.id,
                        buyer_username="BuyerOne",
                        buyer_paid=100000,
                        seller_payout=95000,
                        net_profit=89000,
                        status="closed",
                    )
                    auto_reply = AutoReplyRule(
                        account_id=account.id,
                        trigger_keywords=["наличие", "купить"],
                        response_text="Товар в наличии.",
                        cooldown_sec=30,
                    )
                    log = ActivityLog(
                        account_id=account.id,
                        level="INFO",
                        event_type="order_seen",
                        message="Обнаружен новый заказ",
                    )
                    session.add_all([rule, order, auto_reply, log])
                    await session.commit()

                async with session_factory() as session:
                    stored_user = (await session.execute(select(User))).scalar_one()
                    stored_account = (await session.execute(select(FpAccount))).scalar_one()
                    stored_lot = (await session.execute(select(Lot))).scalar_one()
                    stored_rule = (await session.execute(select(PriceRule))).scalar_one()
                    stored_order = (await session.execute(select(Order))).scalar_one()
                    stored_reply = (await session.execute(select(AutoReplyRule))).scalar_one()
                    stored_log = (await session.execute(select(ActivityLog))).scalar_one()

                self.assertEqual(stored_user.username, "seller")
                self.assertEqual(stored_user.status, "active")
                self.assertEqual(stored_user.telegram_user_id, "100200300")
                self.assertEqual(stored_account.user_id, stored_user.id)
                self.assertNotEqual(stored_account.golden_key_enc, FAKE_GOLDEN_KEY)
                self.assertEqual(
                    decrypt_golden_key(stored_account.golden_key_enc, secret_key=TEST_SECRET),
                    FAKE_GOLDEN_KEY,
                )
                self.assertEqual(
                    decrypt_proxy(stored_account.proxy_url, secret_key=TEST_SECRET),
                    "socks5://proxy.invalid:1080",
                )
                self.assertEqual(stored_account.fp_username, "PilotSeller")
                self.assertTrue(stored_account.is_active)

                self.assertEqual(stored_lot.fp_lot_id, "61000001")
                self.assertEqual(stored_lot.current_price, 9950)
                self.assertEqual(stored_lot.cost_price, 3000)
                self.assertTrue(stored_lot.is_active)

                self.assertTrue(stored_rule.enabled)
                self.assertEqual(stored_rule.min_price, 8500)
                self.assertEqual(stored_rule.max_price, 12000)
                self.assertEqual(stored_rule.include_keywords, ["steam", "eu"])
                self.assertEqual(stored_rule.exclude_keywords, ["пробный"])
                self.assertEqual(stored_rule.competitor_whitelist, ["FastSeller"])

                self.assertEqual(stored_order.fp_order_id, "ABC12345")
                self.assertEqual(stored_order.buyer_paid, 100000)
                self.assertEqual(stored_order.seller_payout, 95000)
                self.assertEqual(stored_order.net_profit, 89000)
                self.assertIsNotNone(stored_order.created_at)

                self.assertEqual(stored_reply.trigger_keywords, ["наличие", "купить"])
                self.assertEqual(stored_reply.response_text, "Товар в наличии.")
                self.assertEqual(stored_reply.cooldown_sec, 30)
                self.assertTrue(stored_reply.enabled)

                self.assertEqual(stored_log.level, "INFO")
                self.assertEqual(stored_log.event_type, "order_seen")
                self.assertEqual(stored_log.message, "Обнаружен новый заказ")
                self.assertIsNotNone(stored_log.created_at)
            finally:
                await engine.dispose()


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class RateLimiterTest(unittest.IsolatedAsyncioTestCase):
    async def test_jitter_delay_between_requests_and_defer(self) -> None:
        clock = FakeClock()
        limiter = FunPayRateLimiter(
            min_delay=1.2,
            max_delay=2.8,
            clock=clock.time,
            sleep=clock.sleep,
            uniform=lambda _a, _b: 2.0,
        )

        async with limiter.limit("account-1"):
            clock.now += 0.3
        async with limiter.limit("account-1"):
            pass

        self.assertEqual(clock.sleeps, [2.0])

        await limiter.defer("account-1", 5.0)
        async with limiter.limit("account-1"):
            pass

        self.assertEqual(clock.sleeps, [2.0, 5.0])

    async def test_semaphore_serializes_concurrent_requests(self) -> None:
        limiter = FunPayRateLimiter(min_delay=0, max_delay=0, max_concurrent=1)
        order: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first() -> None:
            async with limiter.limit("account-a"):
                order.append("a-start")
                first_entered.set()
                await release_first.wait()
                order.append("a-end")

        async def second() -> None:
            async with limiter.limit("account-b"):
                order.append("b-start")

        first_task = asyncio.create_task(first())
        await first_entered.wait()
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(order, ["a-start"])

        release_first.set()
        await asyncio.gather(first_task, second_task)
        self.assertEqual(order, ["a-start", "a-end", "b-start"])

    def test_invalid_delay_bounds_rejected(self) -> None:
        with self.assertRaises(ValueError):
            FunPayRateLimiter(min_delay=-1)
        with self.assertRaises(ValueError):
            FunPayRateLimiter(min_delay=3, max_delay=2)


if __name__ == "__main__":
    unittest.main()
