from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from app.core.database import close_db, get_session_factory, init_db
from app.core.scheduler import SchedulerService
from app.funpay.chat import ChatNotFoundError, ChatService

from app.web.api import router as api, get_scheduler_service, active_account
from app.web.router import install_web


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


app = FastAPI(title="funpay-pilot", lifespan=lifespan)
install_web(app)
app.include_router(api)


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
    text: str | None = None
    message: str | None = None


@app.post("/api/chats/{thread_id}/reply")
async def reply_to_chat(
    thread_id: int,
    payload: ChatReplyRequest,
    request: Request,
) -> dict:
    text = payload.text if payload.text is not None else payload.message
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=422, detail="Reply text must not be empty")
    account = await active_account()
    service = get_chat_service(request)
    try:
        stored = await service.send_reply(thread_id, text, account_id=account.id)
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
