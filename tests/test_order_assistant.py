"""Order-scoped assistant and non-disclosure across conversations."""
import json
import secrets
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.core.models import ChatMessage, ChatThread, Lot, Order, StockItem, utcnow
from app.core.security import encrypt_secret
from app.funpay.ai_responder import AiResponder, HANDOFF
from app.funpay.chat import ChatService
from app.funpay.order_context import context_for, resolve
from app.funpay.parsers import parse_orders
from app.main import app
from tests.test_funpay_client import fixture_html
from tests.test_stage3 import panel  # noqa: F401
from tests.test_stage4 import login, market  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def store(panel, market, monkeypatch):
    web, factory = panel
    await login(web)
    secret = secrets.token_urlsafe()
    now = utcnow()
    async with factory() as db:
        lot = await db.get(Lot, 1)
        lot.ai_instructions = "Откройте настройки, выберите «Активировать» и введите код."
        lot.description = "Регион активации — Европа."
        first = await db.get(Order, 1)
        first.fp_order_id = "EU123"
        first.buyer_id = "7"
        first.created_at = now - timedelta(days=2)
        db.add(StockItem(lot_id=1, order_id=1, is_sold=True, sold_at=now,
                         content=encrypt_secret(secret)))
        db.add(Lot(account_id=1, fp_lot_id="987", title="Minecraft Java",
                   subcategory_id="888", current_price=20000, description="Other product"))
        await db.flush()
        db.add_all([
            Order(account_id=1, fp_order_id="MC456", lot_id=2, title="Minecraft Java",
                  buyer_username="Buyer", buyer_id="7", status="paid", checked_at=now),
            Order(account_id=1, fp_order_id="FOREIGN", lot_id=1, title="Private order",
                  buyer_username="Rival", buyer_id="90", status="paid", checked_at=now),
            Order(account_id=1, fp_order_id="WRONGID", title="Same name different person",
                  buyer_username="Buyer", buyer_id="99", status="paid", checked_at=now),
        ])
        await db.commit()
    assert (await web.post("/api/ai/settings", json={"enabled": True, "debounce_sec": 0, "reply_delay_sec": 0})).is_success
    monkeypatch.setattr(app.state, "chat_service", ChatService(factory), raising=False)
    model = AsyncMock(return_value="Эта версия подходит для Европы.")
    monkeypatch.setattr(AiResponder, "complete", model)
    return web, factory, model, secret


async def ask(factory, text):
    async with factory() as db:
        db.add(ChatMessage(account_id=1, thread_id=1, direction="incoming", text=text,
                           fp_message_id=secrets.token_hex(8)))
        await db.commit()


async def test_marketplace_buyer_id_is_parsed():
    assert parse_orders(fixture_html("orders_trade.html"))[0].buyer_id == "777001"


async def test_card_uses_verified_identity_and_only_public_facts(store):
    web, factory, model, secret = store
    await ask(factory, "А где мой ключ по заказу #eu123?")
    result = await web.get("/api/chats/1/assistant")
    assert result.status_code == 200
    assert all(value not in result.text for value in (secret, "FOREIGN", "WRONGID", "cost", "payout"))
    state = result.json()
    assert len(state["orders"]) == 2 and state["selected_id"] == 1
    assert state["reason"] == "number" and state["intent"] == "delivery"
    assert state["orders"][1]["delivery"] == "sent"
    response = await web.post("/api/chats/1/ai-suggest")
    assert "#EU123" in response.json()["draft"] and "отправлен" in response.json()["draft"]
    assert secret not in response.text and not response.json()["needs_human"]
    model.assert_not_awaited()


@pytest.mark.parametrize("text", ["Где мой заказ?", "Где код по #FOREIGN?", "#EU123 и #MC456", "Заказ #WRONGID"])
async def test_conflicting_unverified_and_ambiguous_orders_get_no_details(store, text):
    web, factory, model, _ = store
    await ask(factory, text)
    response = await web.post("/api/chats/1/ai-suggest")
    assert response.status_code == 200
    assert "номер" in response.json()["draft"].lower()
    assert not any(token in response.text for token in ("EU123", "MC456", "FOREIGN", "WRONGID", "Minecraft"))
    assert (await web.get("/api/chats")).json()[0]["ai_draft_meta"]["source"] == "clarify"
    model.assert_not_awaited()


async def test_manual_choice_is_guarded_and_preview_is_read_only(store, market):
    web, factory, model, _ = store
    await ask(factory, "Когда придет товар?")
    url = "/api/chats/1/ai-suggest"
    for order_id in (3, 4, 999):
        assert (await web.post(url, json={"order_id": order_id})).status_code == 409
    manual = await web.post(url, json={"order_id": 1, "action": "status"})
    assert "#EU123" in manual.json()["draft"]
    before = (await web.get("/api/chats")).json()
    preview = await web.post("/api/ai/test", json={
        "thread_id": 1, "order_id": 2, "question": "Где мой товар?",
    })
    assert "#MC456" in preview.json()["answer"] and preview.json()["needs_human"]
    assert (await web.get("/api/chats")).json() == before
    assert (await web.post("/api/ai/test", json={"thread_id": 1, "order_id": 3, "question": "Где заказ?"})).status_code == 409
    await ask(factory, "Где заказ #MC456?")
    assert (await web.post(url, json={"order_id": 1})).status_code == 409
    model.assert_not_awaited()
    market["send_chat_message"].assert_not_awaited()


async def test_buyer_history_and_lot_instructions_work_without_model(store):
    web, factory, model, _ = store
    await ask(factory, "Интересует заказ №EU123")
    await ask(factory, "А куда вводить код?")
    state = (await web.get("/api/chats/1/assistant")).json()
    assert state["selected_id"] == 1 and state["reason"] == "history"
    draft = (await web.post("/api/chats/1/ai-suggest")).json()["draft"]
    assert "Активировать" in draft and "EU123" in draft and "MC456" not in draft
    model.assert_not_awaited()
    async with factory() as db:
        context = await context_for(db, await db.get(ChatThread, 1))
        by_title = resolve(context.orders, "Когда будет Minecraft?")
        assert by_title.reason == "product" and by_title.selected.number == "MC456"


async def test_selected_model_context_isolated_and_invented_claims_blocked(store):
    web, factory, model, secret = store
    await ask(factory, "Насчёт #EU123, какой регион нужен?")
    result = (await web.post("/api/chats/1/ai-suggest")).json()
    assert "Европы" in result["draft"] and "#EU123" in result["draft"]
    prompt = model.await_args.args[1][-1]["content"]
    context = json.loads(prompt)["context"]
    assert context["selected_order"]["delivery"] == "sent"
    assert "Активировать" in context["selected_order"]["instructions"]
    assert all(s not in prompt for s in ("EU123", "Other product", "MC456", "Private order", "Buyer", secret, "payout"))
    model.return_value = "Ключ отправлен. Будет через 5 минут."
    assert (await web.post("/api/chats/1/ai-suggest")).json() == {"draft": HANDOFF, "needs_human": True}


async def test_stale_draft_rejected_if_order_changes_before_send(store, market):
    web, factory, _, _ = store
    await ask(factory, "Где заказ #EU123?")
    draft = (await web.post("/api/chats/1/ai-suggest")).json()["draft"]
    async with factory() as db:
        (await db.get(Order, 1)).status = "refunded"
        await db.commit()
    response = await web.post("/api/chats/1/reply", json={"text": draft})
    assert response.status_code == 409
    assert not (await web.get("/api/chats")).json()[0]["ai_draft"]
    market["send_chat_message"].assert_not_awaited()


async def test_status_changes_during_model_generation_cancel_auto_send(store, market):
    web, factory, model, _ = store
    await web.post("/api/ai/settings", json={"auto_send": True})
    await ask(factory, "Какой регион для #EU123?")
    async def change(*args):
        async with factory() as db:
            (await db.get(Order, 1)).status = "dispute"
            await db.commit()
        return "Европа"
    model.side_effect = change
    service = AiResponder(factory)
    client = AsyncMock()
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    assert (await web.get("/api/chats")).json()[0]["needs_human"]


async def test_order_states_never_invent_delivery(store):
    from app.funpay.order_context import factual_answer
    web, factory, _, _ = store
    async with factory() as db:
        context = await context_for(db, await db.get(ChatThread, 1), "Где заказ #MC456?")
    for status, delivery, phrase, source in (
        ("paid", "queued", "в очереди", "facts"), ("paid", "reserved", "не удалось подтвердить", "review"),
        ("paid", "empty", "задерживается", "review"), ("pending", "none", "нет подтверждения", "facts"),
        ("closed", "none", "закрыт", "facts"), ("refunded", "none", "отмечен возврат", "facts"),
    ):
        card = replace(context.selected, status=status, delivery=delivery)
        text, kind = factual_answer(replace(context, selected=card), "Где заказ?")
        assert phrase in text and kind == source and "отправлен" not in text
    sent = replace(context.selected, delivery="sent")
    assert factual_answer(replace(context, selected=sent), "Ничего не пришло")[1] == "review"


@pytest.mark.parametrize("number", ["#EU123", "EU123", "№EU123", "Номер заказа EU123"])
async def test_two_message_question_keeps_the_request(store, number):
    web, factory, model, _ = store
    await ask(factory, "Подскажите, как активировать?")
    await ask(factory, number)
    response = (await web.post("/api/chats/1/ai-suggest")).json()
    assert "#EU123" in response["draft"] and "Активировать" in response["draft"]
    assert "MC456" not in response["draft"]
    model.assert_not_awaited()


async def test_no_guessing_other_product_or_fuzzy_lot(store):
    web, factory, model, _ = store
    async with factory() as db:
        thread = await db.get(ChatThread, 1)
        context = await context_for(db, thread, "Статус #MC456")
        card = context.selected
        assert resolve((card,), "Где заказ Steam?").selected is None
        assert resolve((card,), "Где Minecraft 2000?").selected is None
        versions = (replace(card, title="Steam 500"), replace(card, id=9, title="Steam 1 000"))
        assert resolve(versions, "Где Steam 1000?").selected.id == 9
        assert resolve(versions, "Где Steam?").selected is None
        assert resolve((card,), "QQ123XYZ").reason == "unknown"
        assert resolve((card,), "А другой заказ?", history=["#MC456"]).selected is None
        (await db.get(Order, 1)).lot_verified = False
        await db.commit()
    await ask(factory, "Как активировать #EU123?")
    result = (await web.post("/api/chats/1/ai-suggest")).json()
    assert result["needs_human"] and "Активировать" not in result["draft"]
    model.assert_not_awaited()


async def test_missing_delivery_split_into_two_messages_needs_review(store):
    web, factory, model, _ = store
    await ask(factory, "Мне ничего не пришло")
    await ask(factory, "EU123")
    response = (await web.post("/api/chats/1/ai-suggest")).json()
    assert response["needs_human"] and "проверить доставку" in response["draft"]
    model.assert_not_awaited()


async def test_manual_generation_claims_pending_question_once(store):
    web, factory, _, _ = store
    await web.post("/api/ai/settings", json={"auto_send": True})
    await ask(factory, "А где заказ #EU123?")
    result = await web.post("/api/chats/1/ai-suggest")
    assert result.is_success
    client = AsyncMock()
    await AiResponder(factory).process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    assert (await web.get("/api/chats")).json()[0]["ai_draft"] == result.json()["draft"]


async def test_manual_assistant_respects_earlier_conflict_in_batch(store):
    web, factory, model, _ = store
    await ask(factory, "Не работает ключ")
    await ask(factory, "Вот мой номер #EU123")
    draft = (await web.post("/api/chats/1/ai-suggest")).json()
    assert draft == {"draft": HANDOFF, "needs_human": True}
    model.assert_not_awaited()


async def test_seller_message_during_generation_cancels_the_draft(store):
    web, factory, model, _ = store
    await ask(factory, "Какой регион для заказа #EU123?")

    async def seller_intervened(*args):
        async with factory() as db:
            db.add(ChatMessage(account_id=1, thread_id=1, direction="outgoing", is_incoming=False,
                               fp_message_id="seller-response", text="Нужна Европа"))
            await db.commit()
        return "Европа"

    model.side_effect = seller_intervened
    assert (await web.post("/api/chats/1/ai-suggest")).status_code == 409
    assert not (await web.get("/api/chats")).json()[0]["ai_draft"]


async def test_order_navigation_uses_buyer_id_and_active_thread(store):
    web, factory, _, _ = store
    assert (await web.get("/api/orders/1/chat")).json() == {"thread_id": 1, "order_id": 1}
    for number in (3, 4):
        assert (await web.get(f"/api/orders/{number}/chat")).status_code == 409
    assert (await web.get("/api/orders/9999/chat")).status_code == 404
    async with factory() as db:
        thread = await db.get(ChatThread, 1)
        thread.is_active = False
        await db.commit()
    assert (await web.get("/api/orders/1/chat")).status_code == 409


async def test_private_history_is_not_shared_with_provider(store):
    web, factory, model, _ = store
    secret = secrets.token_hex(18)
    async with factory() as db:
        db.add(ChatMessage(account_id=1, thread_id=1, fp_message_id="earlier",
                           text="Мой пароль = " + secret, auto_reply_processed=True))
        await db.commit()
    await ask(factory, "Какой регион активации подходит?")
    await ask(factory, "#EU123")
    draft = (await web.post("/api/chats/1/ai-suggest")).json()
    assert "Европы" in draft["draft"]
    prompt = model.await_args.args[1][-1]["content"]
    assert secret not in prompt and "EU123" not in prompt
    assert "регион активации" in json.loads(prompt)["question"]
    assert (await web.patch("/api/lots/1", json={"ai_instructions": secret})).status_code == 422
    assert (await web.post("/api/ai/settings", json={"system_prompt": secret})).status_code == 422


async def test_new_question_invalidates_previously_rendered_draft(store, market):
    web, factory, _, _ = store
    await ask(factory, "А где #EU123?")
    await web.post("/api/chats/1/ai-suggest", json={"action": "status"})
    old = (await web.get("/api/chats")).json()[0]
    await ask(factory, "А как использовать #EU123?")
    await web.post("/api/chats/1/ai-suggest")
    reply = await web.post("/api/chats/1/reply", json={
        "text": old["ai_draft"], "draft_ref": old["ai_draft_meta"]["ref"],
    })
    assert reply.status_code == 409
    market["send_chat_message"].assert_not_awaited()
    assert "Активировать" in (await web.get("/api/chats")).json()[0]["ai_draft"]


@pytest.mark.parametrize("question, expected, excluded", [
    ("Какой регион активации у заказа #EU123?", "Европа", "Steam"),
    ("На какой платформе использовать #EU123?", "Steam", "Европа"),
    ("Сколько дней действует #EU123?", "30 дней", "Steam"),
    ("Какие регион и платформа у #EU123?", "Steam", "30 дней"),
])
async def test_specific_terms_from_seller_without_model(store, question, expected, excluded):
    web, factory, model, _ = store
    result = await web.patch("/api/lots/1", json={
        "ai_instructions": "Регион — Европа\nПлатформа — Steam\nСрок действия — 30 дней\nОткройте настройки.",
    })
    assert result.is_success
    await ask(factory, question)
    result = (await web.post("/api/chats/1/ai-suggest")).json()
    assert "#EU123" in result["draft"] and expected in result["draft"]
    assert excluded not in result["draft"] and "настройки" not in result["draft"]
    model.assert_not_awaited()


async def test_no_boilerplate_answer_for_specific_question(store):
    web, factory, model, _ = store
    model.return_value = "Здравствуйте! Чем могу помочь?"
    await ask(factory, "Подойдёт ли это для детского аккаунта #EU123?")
    result = (await web.post("/api/chats/1/ai-suggest")).json()
    assert "Чем могу" not in result["draft"] and result["needs_human"]


async def test_foreign_history_and_unrelated_questions_not_used_for_order(store):
    web, factory, model, _ = store
    await ask(factory, "Заказ #MC456")
    await ask(factory, "Это версия для Java?")
    await ask(factory, "Подходит ли #EU123 для телефона?")
    await web.post("/api/chats/1/ai-suggest")
    prompt = model.await_args.args[1][-1]["content"]
    assert "Java" not in prompt and "MC456" not in prompt


async def test_old_knowledge_never_sent_after_seller_updates_it(store):
    web, factory, model, _ = store
    await web.post("/api/ai/settings", json={"auto_send": True})
    await ask(factory, "Подойдёт ли #EU123 для телефона?")

    async def updated(*args):
        await web.post("/api/ai/settings", json={"system_prompt": "Только для компьютера"})
        return "Да, подходит."

    model.side_effect = updated
    client = AsyncMock()
    service = AiResponder(factory)
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    model.side_effect = None
    model.return_value = json.dumps(dict(reply="Только для компьютера.", intent="pre_sale",
                                         confidence=1, needs_human=False, summary_for_seller="Платформа"))
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_awaited_once()
    assert "Только для компьютера" in client.send_chat_message.await_args.args[1]
