"""Authenticated AI settings, draft and preview endpoints."""
from time import perf_counter
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import Field, field_validator
from sqlalchemy import select, update

from app.core.database import get_session_factory
from app.core.models import AiSettings, ChatMessage, ChatThread, Lot, Order
from app.core.security import decrypt_secret, encrypt_secret
from app.funpay.ai_responder import AiResponder, AiUnavailable, NoQuestion, validate_knowledge, validate_url
from app.funpay.order_context import InvalidOrderChoice, buyer_orders, context_for
from app.web.api import Account, DB, Payload, owned

router = APIRouter(prefix="/api")
UNAVAILABLE = "Проверьте адрес, модель и ключ ИИ. Ответ провайдера не получен."


class SettingsPatch(Payload):
    debounce_sec: float = Field(5, ge=0, le=60)
    min_confidence_auto_send: float = Field(.75, ge=0, le=1)
    enabled: bool = False
    provider_type: Literal["local_ollama", "openai_compatible"] = "local_ollama"
    base_url: str = Field("http://localhost:11434/v1", min_length=1, max_length=1024)
    api_key: str | None = Field(None, exclude=True, repr=False, max_length=4096, pattern=r"^[!-~]*$")
    model_name: str = Field("llama3.2", min_length=1, max_length=160)
    system_prompt: str = Field("", max_length=16000)
    tone: Literal["friendly", "concise", "gamer", "formal"] = "friendly"
    auto_send: bool = False
    max_history_messages: int = Field(8, ge=1, le=50)
    reply_delay_sec: float = Field(2.0, ge=0, le=60)

    _knowledge = field_validator("system_prompt")(validate_knowledge)


class Suggestion(Payload):
    order_id: int | None = Field(None, gt=0)
    action: Literal["reply", "status", "instructions"] = "reply"


class Question(Payload):
    thread_id: int | None = Field(None, gt=0)
    order_id: int | None = Field(None, gt=0)
    question: str = Field(min_length=1, max_length=4000)


def public_settings(config: AiSettings) -> dict:
    result = {name: getattr(config, name) for name in SettingsPatch.model_fields if name != "api_key"}
    key = decrypt_secret(config.api_key) if config.api_key else None
    result["api_key"] = ("****" + (key[-4:] if len(key) > 4 else "")) if key else None
    return result


async def settings_for(account, db) -> AiSettings:
    config = await db.scalar(select(AiSettings).where(AiSettings.account_id == account.id))
    return config or AiSettings(account_id=account.id, **SettingsPatch().model_dump())


@router.get("/ai/settings")
async def get_settings(account: Account, db: DB):
    return public_settings(await settings_for(account, db))


@router.post("/ai/settings")
async def save_settings(body: SettingsPatch, account: Account, db: DB):
    config = await settings_for(account, db)
    changes = body.model_dump(exclude_unset=True)
    provider = changes.get("provider_type", config.provider_type)
    try:
        base_url = validate_url(provider, changes.get("base_url", config.base_url))
    except ValueError:
        raise HTTPException(422, "Используйте локальный адрес Ollama или HTTPS-адрес API") from None

    keep = "api_key" not in body.model_fields_set or (body.api_key or "").startswith("****")
    if keep and config.api_key and config.base_url != base_url:
        raise HTTPException(422, "При смене адреса введите новый ключ или очистите старый")
    if not keep:
        if body.api_key and (len(body.api_key) < 5 or body.api_key in base_url):
            raise HTTPException(422, "Проверьте ключ API")
        config.api_key = encrypt_secret(body.api_key) if body.api_key else None
    changes["base_url"] = base_url
    for name, value in changes.items():
        setattr(config, name, value)
    db.add(config)
    await db.commit()
    return public_settings(config)


@router.get("/orders/{order_id}/chat")
async def order_chat(order_id: int, account: Account, db: DB):
    """Reuse the same identity checks as the assistant before selecting a dialog."""
    order = await owned(db, Order, order_id, account)
    base = select(ChatThread).where(
        ChatThread.account_id == account.id, ChatThread.is_active.is_(True),
    ).limit(2)
    matches = []
    if order.buyer_id:
        matches = list(await db.scalars(base.where(ChatThread.buyer_id == order.buyer_id)))
    if not matches and order.buyer_username:
        by_name = base.where(ChatThread.buyer_username == order.buyer_username)
        if order.buyer_id:
            by_name = by_name.where(ChatThread.buyer_id.is_(None))
        matches = list(await db.scalars(by_name))
    if len(matches) != 1 or not any(c.id == order_id for c in await buyer_orders(db, matches[0])):
        raise HTTPException(409, "Не удалось однозначно определить диалог. Синхронизируйте чаты и заказы")
    return {"thread_id": matches[0].id, "order_id": order_id}


@router.get("/chats/{thread_id}/assistant")
async def assistant_context(thread_id: int, account: Account, db: DB):
    thread = await owned(db, ChatThread, thread_id, account)
    context = await context_for(db, thread)
    return context.public()


@router.post("/ai/test")
async def sandbox(body: Question, account: Account, db: DB):
    if body.order_id and not body.thread_id:
        raise HTTPException(422, "Выберите диалог для проверки заказа")
    thread = await owned(db, ChatThread, body.thread_id, account) if body.thread_id else None
    config = await settings_for(account, db)
    await db.commit()  # Release the read transaction before external I/O.
    started = perf_counter()
    try:
        reply = await AiResponder(get_session_factory()).prepare(
            config, body.question, thread, order_id=body.order_id, fallback=False,
        )
    except InvalidOrderChoice:
        raise HTTPException(409, "Выберите заказ из этого диалога и проверьте его номер") from None
    except AiUnavailable:
        raise HTTPException(502, UNAVAILABLE) from None
    return {"answer": reply.text, "elapsed_ms": round((perf_counter() - started) * 1000),
            "source": reply.source, "needs_human": reply.needs_human}


@router.post("/chats/{thread_id}/ai-suggest")
async def suggest(thread_id: int, account: Account, db: DB, body: Suggestion | None = None):
    thread = await owned(db, ChatThread, thread_id, account)
    config = await settings_for(account, db)
    await db.commit()  # Release the read transaction before external I/O.
    try:
        return await AiResponder(get_session_factory()).suggest(
            config, thread, **(body or Suggestion()).model_dump()
        )
    except InvalidOrderChoice:
        raise HTTPException(409, "Номер заказа в вопросе не совпадает с выбранным заказом") from None
    except AiUnavailable:
        raise HTTPException(502, UNAVAILABLE) from None
    except NoQuestion:
        raise HTTPException(409, "Сообщение или заказ изменились. Проверьте диалог и повторите запрос") from None


@router.post("/chats/{thread_id}/resume-ai")
async def resume(thread_id: int, account: Account, db: DB):
    thread = await owned(db, ChatThread, thread_id, account)
    # Don't answer messages received while the thread was manually managed.
    if thread.needs_human:
        await db.execute(update(ChatMessage).where(
            ChatMessage.account_id == account.id, ChatMessage.thread_id == thread_id,
            ChatMessage.direction == "incoming",
        ).values(auto_reply_processed=True))
        thread.needs_human = False
        thread.ai_draft = None
        thread.ai_draft_meta = None
        await db.commit()
    return {"needs_human": False}


@router.post("/ai/improve-lot/{lot_id}")
async def improve_lot(lot_id: int, account: Account, db: DB):
    from app.funpay.bumper import radar

    lot = await owned(db, Lot, lot_id, account)
    config = await settings_for(account, db)
    await db.commit()  # Release the read transaction before external I/O.
    competitors = await radar(account, lot)
    try:
        return await AiResponder(get_session_factory()).improve(config, lot, competitors)
    except AiUnavailable:
        raise HTTPException(502, UNAVAILABLE) from None
