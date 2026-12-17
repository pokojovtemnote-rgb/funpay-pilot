import json
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core import database
from app.core.config import get_settings
from app.core.models import (
    AiSettings, AutoReplyRule, ChatMessage, ChatThread, FpAccount, Lot, Order, StockItem, User,
)
from app.core.security import decrypt_secret, encrypt_secret
from app.funpay.ai_responder import AiResponder, HANDOFF, dispute
from app.funpay.chat import AutoReplyService
from app.main import app


@pytest_asyncio.fixture
async def shop(monkeypatch):
    engine = database.create_engine("sqlite+aiosqlite:///:memory:")
    await database.init_db(engine)
    factory = database.create_session_factory(engine)
    monkeypatch.setattr(database, "_session_factory", factory)
    monkeypatch.setattr(get_settings(), "app_secret_key", secrets.token_urlsafe())
    async with factory() as db:
        db.add(User(username="shop", password_hash="!"))
        db.add(FpAccount(user_id=1, golden_key_enc=encrypt_secret(secrets.token_hex()),
                         fp_username="owner", fp_user_id="99", user_agent="test"))
        db.add(Lot(account_id=1, fp_lot_id="12", subcategory_id="4", title="Test Game",
                   description="EU only", current_price=5000))
        db.add(ChatThread(account_id=1, chat_id="2", node="2", buyer_username="buyer"))
        await db.flush()
        db.add(AiSettings(account_id=1, enabled=True, reply_delay_sec=0))
        db.add(AutoReplyRule(account_id=1, trigger_keywords=["привет"], response_text="Добрый день!"))
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="1", text="Привет"))
        await db.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.parametrize("question", [
    "Возврат", "арбитраж!", "НЕ   работает", "получил бан", "жалоба", "обман", "верни деньги",
])
def test_dispute(question):
    assert dispute(question)
    assert not dispute("Можете объяснить условия банка?")


@pytest.mark.asyncio
async def test_private_context_and_draft(shop):
    secret, product = secrets.token_hex(), secrets.token_hex()
    async with shop() as db:
        config = await db.get(AiSettings, 1)
        config.api_key = encrypt_secret(secret)
        db.add(Order(account_id=1, fp_order_id="a", title="Own order", buyer_username="buyer"))
        db.add(Order(account_id=1, fp_order_id="b", title="Other buyer", buyer_username="another"))
        db.add(StockItem(lot_id=1, content=encrypt_secret(product)))
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="0", text=product,
                           direction="outgoing", is_incoming=False))
        await db.commit()

    def provider(req):
        assert req.url.path == "/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer " + secret
        prompt = req.content.decode()
        assert all(s not in prompt for s in (secret, product, "Other buyer"))
        context = json.loads(req.read())["messages"][-1]["content"]
        assert "Own order" in context and "EU only" in context
        assert json.loads(context)["context"]["lots"][0]["available_keys"] == 1
        return httpx.Response(200, json={"choices":[{"message":{"content":"Добро пожаловать!"}}]})

    client = AsyncMock()
    service = AiResponder(shop, transport=httpx.MockTransport(provider))
    await service.process_pending(1, client=client)
    await AutoReplyService(shop).process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    async with shop() as db:
        assert (await db.get(ChatThread, 1)).ai_draft == "Добро пожаловать!"
        assert (await db.get(ChatMessage, 1)).auto_reply_processed


@pytest.mark.asyncio
async def test_dispute_stops_all_automatic_replies(shop):
    async with shop() as db:
        (await db.get(AiSettings, 1)).auto_send = True
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="2", text="Нужен возврат!"))
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="3", text="Привет"))
        await db.commit()

    def forbidden(request):
        raise AssertionError("Disputes must never reach the LLM")

    service = AiResponder(shop, transport=httpx.MockTransport(forbidden))
    client = AsyncMock()
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_awaited_once_with("2", HANDOFF, node="2")
    async with shop() as db:
        assert (await db.get(ChatThread, 1)).needs_human
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="4", text="Привет"))
        await db.commit()
    await service.process_pending(1, client=client)
    await AutoReplyService(shop).process_pending(1, client=client)
    assert client.send_chat_message.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [False, True])
async def test_provider_timeout_falls_back_without_duplicate(shop, send):
    async with shop() as db:
        (await db.get(AiSettings, 1)).auto_send = send
        await db.commit()

    def offline(request):
        raise httpx.ReadTimeout("offline")

    service = AiResponder(shop, transport=httpx.MockTransport(offline))
    client = AsyncMock()
    for _ in range(2):
        await service.process_pending(1, client=client)
        await AutoReplyService(shop).process_pending(1, client=client)
    if send:
        client.send_chat_message.assert_awaited_once_with("2", "Добрый день!", node="2")
    else:
        client.send_chat_message.assert_not_awaited()
        async with shop() as db:
            assert (await db.get(ChatThread, 1)).ai_draft == "Добрый день!"


@pytest.mark.asyncio
async def test_ai_api(shop, panel_auth, monkeypatch):
    provider = AsyncMock(return_value="В наличии")
    monkeypatch.setattr(AiResponder, "complete", provider)
    key = secrets.token_hex()
    async with httpx.AsyncClient(base_url="http://test", auth=panel_auth,
                                 transport=httpx.ASGITransport(app=app)) as c:
        result = await c.post("/api/ai/settings", json={"api_key":key, "tone":"formal"})
        assert result.status_code == 200 and key not in result.text
        assert (await c.get("/api/ai/settings")).json()["api_key"] == "****" + key[-4:]
        async with shop() as db:
            settings = await db.scalar(select(AiSettings))
            assert settings.api_key != key and decrypt_secret(settings.api_key) == key
        changed = await c.post("/api/ai/settings", json={
            "base_url":"https://different.invalid/v1", "provider_type":"openai_compatible",
        })
        assert changed.status_code == 422
        unsafe = await c.post("/api/ai/settings", json={"base_url":"http://notlocal.invalid"})
        assert unsafe.status_code == 422
        sandbox = (await c.post("/api/ai/test", json={"question":"Есть товар?"})).json()
        assert sandbox["answer"] == "В наличии" and sandbox["elapsed_ms"] >= 0
        assert (await c.post("/api/chats/1/ai-suggest")).json()["draft"] == "В наличии"
        provider.return_value = "Верну деньги и дам скидку"
        assert (await c.post("/api/chats/1/ai-suggest")).json() == {
            "draft": HANDOFF, "needs_human": True,
        }
        assert not (await c.post("/api/chats/1/resume-ai")).json()["needs_human"]
        monkeypatch.setattr("app.funpay.bumper.radar", AsyncMock(return_value=[]))
        provider.return_value = json.dumps({"titles":["A","B","C"],"description":"Copy"})
        improved = await c.post("/api/ai/improve-lot/1")
        assert improved.json()["titles"] == ["A", "B", "C"]
        provider.return_value = "{}"
        assert (await c.post("/api/ai/improve-lot/1")).status_code == 502
