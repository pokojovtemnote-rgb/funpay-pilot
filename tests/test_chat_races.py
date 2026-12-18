"""Reproduce concurrent user actions at known network boundaries, without sleeps."""
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core import database
from app.core.models import (
    AiSettings, AutoReplyRule, ChatMessage, ChatThread, FpAccount, User,
)
from app.core.scheduler import SchedulerService
from app.funpay.ai_responder import AiResponder, HANDOFF, NoQuestion
from app.funpay.chat import AutoReplyService, ChatService
from app.funpay.exceptions import FunPayError, FunPayRequestError
from app.funpay.parsers import FunPayChatHistory, FunPayChatMessage, FunPayChatThread


@pytest_asyncio.fixture
async def shop():
    engine = database.create_engine("sqlite+aiosqlite:///:memory:")
    await database.init_db(engine)
    factory = database.create_session_factory(engine)
    async with factory() as db:
        db.add(User(username="shop", password_hash="!"))
        db.add(FpAccount(user_id=1, golden_key_enc="", user_agent="test", fp_user_id="10"))
        db.add(AutoReplyRule(account_id=1, trigger_keywords=["привет"], response_text="Шаблон"))
        await db.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


def inbox(client, *messages):
    client.get_chat_threads.return_value = [
        FunPayChatThread("7", "7", "buyer", messages[-1], True)
    ] if messages else []
    client.get_chat_history.return_value = FunPayChatHistory("7", "buyer", "20", [
        FunPayChatMessage(str(i), "7", "20", "buyer", text, "incoming", True, False)
        for i, text in enumerate(messages, 1)
    ])


async def empty_then_new(factory):
    client = AsyncMock()
    inbox(client)
    await ChatService(factory).sync_account(1, client=client)
    inbox(client, "Привет")
    await ChatService(factory).sync_account(1, client=client)
    return client


@pytest.mark.asyncio
async def test_empty_baseline_and_uncertain_classic_post(shop):
    client = await empty_then_new(shop)
    client.send_chat_message.side_effect = FunPayRequestError("timeout")
    classic = AutoReplyService(shop)
    result = await classic.process_pending(1, client=client)
    assert result[0].status == "error"
    assert await classic.process_pending(1, client=client) == []
    client.send_chat_message.assert_awaited_once_with("7", "Шаблон", node="7")


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_manual_sync_during_generation_cannot_bypass_handoff(shop, monkeypatch, auto):
    client = await empty_then_new(shop)
    async with shop() as db:
        db.add(AiSettings(account_id=1, enabled=True, auto_send=auto, debounce_sec=0, reply_delay_sec=0))
        await db.commit()
    scheduler = SchedulerService(shop, client_factory=lambda _: client)

    async def generate(*args):
        assert not scheduler.sync_lock.locked()
        async with scheduler.sync_lock:
            inbox(client, "Привет", "Привет, верни деньги")
            await scheduler.chat_service.sync_account(1, client=client)
        return "Неактуальный ответ"

    monkeypatch.setattr(AiResponder, "complete", generate)
    await scheduler.run_chat_cycle()
    client.send_chat_message.assert_not_awaited()
    async with shop() as db:
        assert not (await db.get(ChatMessage, 2)).auto_reply_processed
        assert (await db.get(ChatThread, 1)).ai_draft is None
    await scheduler.run_chat_cycle()
    async with shop() as db:
        thread = await db.get(ChatThread, 1)
        assert thread.needs_human
        assert thread.ai_draft == HANDOFF
    client.send_chat_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_question_while_sending_retains_unread_state(shop):
    client = await empty_then_new(shop)

    async def during_send(*args, **kwargs):
        inbox(client, "Привет", "А скидки есть?")
        await ChatService(shop).sync_account(1, client=client)

    client.send_chat_message.side_effect = during_send
    await ChatService(shop).send_reply(1, "Добрый день!", client=client)
    async with shop() as db:
        first, second = (await db.scalars(select(ChatMessage).where(
            ChatMessage.is_incoming.is_(True)
        ).order_by(ChatMessage.id))).all()
        assert first.auto_reply_processed and first.is_read
        assert not second.auto_reply_processed and not second.is_read
        thread = await db.get(ChatThread, 1)
        assert thread.unread_count == 1
        assert thread.last_message_text == second.text


@pytest.mark.asyncio
async def test_manual_reply_wins_while_model_generates(shop):
    client = await empty_then_new(shop)
    async with shop() as db:
        db.add(AiSettings(account_id=1, enabled=True, auto_send=True, debounce_sec=0, reply_delay_sec=0))
        await db.commit()

    async def generate(*args):
        await ChatService(shop).send_reply(1, "Ручной ответ", client=client)
        return "ИИ"

    service = AiResponder(shop)
    service.complete = generate
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_awaited_once_with("7", "Ручной ответ", node="7")


@pytest.mark.asyncio
async def test_suggest_rejects_stale_draft(shop):
    client = await empty_then_new(shop)
    async with shop() as db:
        settings = AiSettings(account_id=1)
        db.add(settings)
        await db.commit()
        thread = await db.get(ChatThread, 1)

    async def generate(*args):
        inbox(client, "Привет", "Товар не работает")
        await ChatService(shop).sync_account(1, client=client)
        return "Черновик по старому вопросу"

    service = AiResponder(shop)
    service.complete = generate
    with pytest.raises(NoQuestion):
        await service.suggest(settings, thread)
    async with shop() as db:
        assert (await db.get(ChatThread, 1)).ai_draft is None


@pytest.mark.asyncio
async def test_disabling_provider_stops_disclosure_of_queued_questions(shop):
    client = await empty_then_new(shop)
    async with shop() as db:
        db.add(AiSettings(account_id=1, enabled=True, auto_send=True, debounce_sec=0, reply_delay_sec=0))
        db.add(ChatThread(account_id=1, chat_id="8", node="8", buyer_username="other"))
        await db.flush()
        db.add(ChatMessage(account_id=1, thread_id=2, fp_message_id="2", text="Другой вопрос"))
        await db.commit()

    async def disable(*args):
        async with shop() as db:
            (await db.get(AiSettings, 1)).enabled = False
            await db.commit()
        return "Ответ"

    service = AiResponder(shop)
    service.complete = AsyncMock(side_effect=disable)
    await service.process_pending(1, client=client)
    # Up to three already in-flight conversations may finish after disabling.
    assert 1 <= service.complete.await_count <= 2
    before = service.complete.await_count
    await service.process_pending(1, client=client)
    assert service.complete.await_count == before
    client.send_chat_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_buyer_history_is_never_imported(shop):
    client = AsyncMock()
    inbox(client, "Скрытый вопрос другого покупателя")
    client.get_chat_threads.return_value = [FunPayChatThread("7", "7", "other", "", True)]
    with pytest.raises(FunPayError):
        await ChatService(shop).sync_account(1, client=client)
    async with shop() as db:
        assert await db.scalar(select(ChatMessage)) is None
        assert not (await db.get(FpAccount, 1)).chats_initialized

@pytest.mark.asyncio
async def test_sync_checks_only_changed_chats_and_preserves_remote_read_state(shop):
    from dataclasses import replace

    client = AsyncMock()
    service = ChatService(shop)
    inbox(client, "Архив")
    shortcut = replace(client.get_chat_threads.return_value[0], unread=False, last_message_id="1")
    client.get_chat_threads.return_value = [shortcut]
    first = await service.sync_account(1, client=client)
    assert first.new_messages_count == 1
    async with shop() as db:
        assert (await db.get(ChatMessage, 1)).is_read
        assert (await db.get(ChatThread, 1)).unread_count == 0
    second = await service.sync_account(1, client=client)
    assert second.threads_count == 1 and second.new_messages_count == 0
    client.get_chat_history.assert_awaited_once()
    inbox(client, "Архив", "Привет")
    client.get_chat_threads.return_value = [replace(shortcut, last_message_id="2", unread=True)]
    assert (await service.sync_account(1, client=client)).new_messages_count == 1
    assert client.get_chat_history.await_count == 2
    # Without a remote marker even identical previews can be a new message.
    inbox(client, "Архив", "Привет", "Привет")
    assert (await service.sync_account(1, client=client)).new_messages_count == 1
    assert client.get_chat_history.await_count == 3


@pytest.mark.asyncio
async def test_answer_from_funpay_site_cancels_pending_reply(shop):
    client = await empty_then_new(shop)
    async with shop() as db:
        db.add(AiSettings(account_id=1, enabled=True, auto_send=True, debounce_sec=0, reply_delay_sec=0))
        await db.commit()

    async def during_generation(*args):
        client.get_chat_history.return_value.messages.append(
            FunPayChatMessage("2", "7", "10", "seller", "Отвечу сам", "outgoing", False, False)
        )
        await ChatService(shop).sync_account(1, client=client)
        return "Запоздалый ответ"

    service = AiResponder(shop)
    service.complete = during_generation
    await service.process_pending(1, client=client)
    client.send_chat_message.assert_not_awaited()
    async with shop() as db:
        assert (await db.get(ChatMessage, 1)).auto_reply_processed
        assert (await db.get(ChatThread, 1)).ai_draft is None


@pytest.mark.asyncio
async def test_remote_answer_does_not_consume_followup_in_same_import(shop):
    client = await empty_then_new(shop)
    client.get_chat_history.return_value.messages.extend([
        FunPayChatMessage("2", "7", "10", "seller", "Привет", "outgoing", False, False),
        FunPayChatMessage("3", "7", "20", "buyer", "Ещё вопрос", "incoming", True, False),
    ])
    await ChatService(shop).sync_account(1, client=client)
    async with shop() as db:
        assert (await db.get(ChatMessage, 1)).auto_reply_processed
        assert not (await db.get(ChatMessage, 3)).auto_reply_processed


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_remote_echo_is_not_duplicated_or_treated_as_a_new_manual_reply(shop, automatic):
    client = await empty_then_new(shop)
    service = ChatService(shop)
    if automatic:
        await AutoReplyService(shop).process_pending(1, client=client)
    else:
        await service.send_reply(1, "Шаблон", client=client)
    client.get_chat_history.return_value.messages.extend([
        FunPayChatMessage("2", "7", "20", "buyer", "Новый вопрос", "incoming", True, False),
        FunPayChatMessage("3", "7", "10", "seller", "Шаблон", "outgoing", False, False),
    ])
    await service.sync_account(1, client=client)
    await service.sync_account(1, client=client)
    async with shop() as db:
        outgoing, = (await db.scalars(select(ChatMessage).where(
            ChatMessage.direction == "outgoing"
        ))).all()
        assert outgoing.fp_message_id == "3" and outgoing.is_automatic is automatic
        latest = await db.scalar(select(ChatMessage).where(ChatMessage.fp_message_id == "2"))
        assert not latest.auto_reply_processed
