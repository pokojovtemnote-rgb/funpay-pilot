from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from app.core.database import close_db, get_session_factory, init_db
from app.core.scheduler import SchedulerService
from app.funpay.chat import ChatNotFoundError, ChatService, OutdatedDraft

from app.web.api import router as api, get_scheduler_service, Account
from app.web.router import install_web
from app.web.ai import router as ai
from app.web.owner import router as owner
from app.web.stock import router as stock


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    scheduler = SchedulerService()
    app.state.scheduler = scheduler
    app.state.chat_service = ChatService(get_session_factory())
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown()
        await close_db()


app = FastAPI(title="FunPay Pilot", version="2.2.0", lifespan=lifespan)
install_web(app)
app.include_router(api)
app.include_router(ai)
app.include_router(stock)
app.include_router(owner)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def get_chat_service(request: Request) -> ChatService:
    service = getattr(request.app.state, "chat_service", None)
    if service is None:
        service = ChatService(get_session_factory())
        request.app.state.chat_service = service
    return service


@app.post("/api/scheduler/pause")
async def pause_scheduler(request: Request) -> dict:
    service = get_scheduler_service(request)
    service.pause()
    return {"status": "paused", **service.status()}


@app.post("/api/scheduler/resume")
async def resume_scheduler(request: Request) -> dict:
    service = get_scheduler_service(request)
    service.resume()
    return {"status": "resumed", **service.status()}


@app.get("/api/scheduler/status")
async def scheduler_status(request: Request) -> dict:
    service = get_scheduler_service(request)
    return service.status()


class ChatReplyRequest(BaseModel):
    draft_ref: str | None = None
    text: str | None = None
    message: str | None = None


@app.post("/api/chats/{thread_id}/reply")
async def reply_to_chat(
    thread_id: int,
    payload: ChatReplyRequest,
    request: Request,
    account: Account,
) -> dict:
    text = payload.text if payload.text is not None else payload.message
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=422, detail="Reply text must not be empty")
    service = get_chat_service(request)
    try:
        stored = await service.send_reply(thread_id, text, account_id=account.id,
                                          draft_ref=payload.draft_ref)
    except OutdatedDraft:
        raise HTTPException(409, "Заказ или переписка изменились. Обновите черновик перед отправкой") from None
    except ChatNotFoundError:
        raise HTTPException(status_code=404, detail="Chat thread not found") from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Не удалось подготовить ответ") from None
    return {
        "status": "sent",
        "thread_id": thread_id,
        "message_id": stored.id,
        "text": stored.text,
        "direction": stored.direction,
        "is_read": stored.is_read,
    }
